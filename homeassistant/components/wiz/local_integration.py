"""Ingest of the WiZ app's "Local integrations" home export.

The WiZ app (Settings → Integrations → Local integrations → get the link)
produces a short-lived presigned URL to a JSON dump of the home: the per-home
``udp_signing_key`` plus the user's names/rooms/groups for every device. We
fetch it once (the presigned URL expires in minutes), parse it, and persist the
result in an HA Store. Each per-bulb config entry then looks up its signing key
and friendly metadata by MAC. Refreshing is a re-paste of a new link.
"""

import logging
from typing import Any

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store

from .const import STORAGE_KEY, STORAGE_VERSION

_LOGGER = logging.getLogger(__name__)


def normalize_mac(mac: str) -> str:
    """Lowercase, strip separators -> 'cc4085401abe'."""
    return "".join(c for c in (mac or "").lower() if c in "0123456789abcdef")


class LocalIntegrationError(Exception):
    """Raised when the export link cannot be fetched or parsed."""


class LocalIntegration:
    """Loads, parses, and persists the WiZ home export."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the local-integration store."""
        self._hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.data: dict[str, Any] = {}

    async def async_load(self) -> None:
        """Load the persisted export (if any)."""
        self.data = await self._store.async_load() or {}

    async def async_import_url(self, url: str) -> dict[str, Any]:
        """Fetch the presigned export URL, parse, persist, and return it."""
        session = async_get_clientsession(self._hass)
        try:
            async with session.get(
                url, timeout=aiohttp.ClientTimeout(total=30)
            ) as resp:
                resp.raise_for_status()
                raw = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise LocalIntegrationError(str(err)) from err
        if not isinstance(raw, dict) or "udp_signing_key" not in raw:
            raise LocalIntegrationError("not a WiZ local-integration export")
        self.data = self._parse(raw)
        await self._store.async_save(self.data)
        return self.data

    @staticmethod
    def _parse(raw: dict[str, Any]) -> dict[str, Any]:
        rooms = {r["room_id"]: r.get("name") for r in raw.get("rooms", [])}
        groups = {g["group_id"]: g.get("name") for g in raw.get("groups", [])}
        devices: dict[str, dict[str, Any]] = {}
        for dev in raw.get("devices", []):
            mac = normalize_mac(dev.get("mac_address", ""))
            if not mac:
                continue
            devices[mac] = {
                "name": dev.get("name"),
                "room": rooms.get(dev.get("room_id")),
                "group": groups.get(dev.get("group_id")),
            }
        return {
            "home_id": raw.get("home_id"),
            "home_name": raw.get("name"),
            "signing_key": raw.get("udp_signing_key"),
            "devices": devices,
        }

    @property
    def signing_key(self) -> str | None:
        """The per-home udp_signing_key (hex), or None if not imported."""
        return self.data.get("signing_key")

    @property
    def devices(self) -> dict[str, dict[str, Any]]:
        """All imported devices, keyed by normalized MAC -> {name,room,group}."""
        return self.data.get("devices", {})

    def device_meta(self, mac: str | None) -> dict[str, Any]:
        """Friendly metadata ({name, room, group}) for a bulb MAC."""
        if not mac:
            return {}
        return self.data.get("devices", {}).get(normalize_mac(mac), {})
