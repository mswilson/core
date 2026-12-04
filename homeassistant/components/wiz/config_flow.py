"""Config flow for WiZ Platform."""

import logging
from typing import Any, override

import probatio
from pywizlight import BulbType, wizlight
from pywizlight.discovery import DiscoveredBulb
from pywizlight.exceptions import WizLightConnectionError, WizLightTimeOutError

from homeassistant.components import onboarding
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_DEVICE, CONF_HOST
from homeassistant.core import callback
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from homeassistant.util.network import is_ip_address

from .const import (
    CONF_HOME_ID,
    CONF_LOCAL_INTEGRATION,
    DATA_LOCAL_INTEGRATION,
    DEFAULT_NAME,
    DISCOVER_SCAN_TIMEOUT,
    DOMAIN,
    WIZ_CONNECT_EXCEPTIONS,
)
from .discovery import async_discover_devices
from .local_integration import LocalIntegration, LocalIntegrationError, normalize_mac
from .utils import _short_mac, name_from_bulb_type_and_mac

_LOGGER = logging.getLogger(__name__)

CONF_URL = "url"


class WizConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for WiZ."""

    VERSION = 1

    _discovered_device: DiscoveredBulb
    _name: str

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._discovered_devices: dict[str, DiscoveredBulb] = {}

    @override
    async def async_step_dhcp(
        self, discovery_info: DhcpServiceInfo
    ) -> ConfigFlowResult:
        """Handle discovery via dhcp."""
        self._discovered_device = DiscoveredBulb(
            discovery_info.ip, discovery_info.macaddress
        )
        return await self._async_handle_discovery()

    @override
    async def async_step_integration_discovery(
        self, discovery_info: dict[str, str]
    ) -> ConfigFlowResult:
        """Handle integration discovery."""
        self._discovered_device = DiscoveredBulb(
            discovery_info["ip_address"], discovery_info["mac_address"]
        )
        return await self._async_handle_discovery()

    async def _async_handle_discovery(self) -> ConfigFlowResult:
        """Handle any discovery."""
        device = self._discovered_device
        _LOGGER.debug("Discovered device: %s", device)
        ip_address = device.ip_address
        mac = device.mac_address
        await self.async_set_unique_id(mac)
        self._abort_if_unique_id_configured(updates={CONF_HOST: ip_address})
        await self._async_connect_discovered_or_abort()
        return await self.async_step_discovery_confirm()

    async def _async_connect_discovered_or_abort(self) -> None:
        """Connect to the device and verify its responding."""
        device = self._discovered_device
        bulb = wizlight(device.ip_address)
        try:
            bulbtype = await bulb.get_bulbtype()
        except WIZ_CONNECT_EXCEPTIONS as ex:
            _LOGGER.debug(
                "Failed to connect to %s during discovery: %s",
                device.ip_address,
                ex,
                exc_info=True,
            )
            raise AbortFlow("cannot_connect") from ex
        finally:
            await bulb.async_close()
        self._name = name_from_bulb_type_and_mac(bulbtype, device.mac_address)

    async def async_step_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer to set up the discovered device or import the whole home."""
        if not onboarding.async_is_onboarded(self.hass):
            # During onboarding, add the device immediately (low friction).
            return await self._async_create_discovered_device()

        placeholders = {"name": self._name, "host": self._discovered_device.ip_address}
        self.context["title_placeholders"] = placeholders
        return self.async_show_menu(
            step_id="discovery_confirm",
            menu_options=["discovery_confirm_device", "link"],
            description_placeholders=placeholders,
        )

    async def async_step_discovery_confirm_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set up just the discovered device."""
        return await self._async_create_discovered_device()

    async def _async_create_discovered_device(self) -> ConfigFlowResult:
        """Create the entry for the discovered device, re-checking it is there."""
        # Make sure the device is still there and update the name if the
        # firmware has auto updated since discovery.
        await self._async_connect_discovered_or_abort()
        return self.async_create_entry(
            title=self._name,
            data={CONF_HOST: self._discovered_device.ip_address},
        )

    async def async_step_pick_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the step to pick discovered device."""
        if user_input is not None:
            device = self._discovered_devices[user_input[CONF_DEVICE]]
            await self.async_set_unique_id(device.mac_address, raise_on_progress=False)
            bulb = wizlight(device.ip_address)
            try:
                bulbtype = await bulb.get_bulbtype()
            except WIZ_CONNECT_EXCEPTIONS:
                return self.async_abort(reason="cannot_connect")
            finally:
                await bulb.async_close()

            return self.async_create_entry(
                title=name_from_bulb_type_and_mac(bulbtype, device.mac_address),
                data={CONF_HOST: device.ip_address},
            )

        current_unique_ids = self._async_current_ids(include_ignore=False)
        current_hosts = {
            entry.data[CONF_HOST]
            for entry in self._async_current_entries(include_ignore=False)
        }
        discovered_devices = await async_discover_devices(
            self.hass, DISCOVER_SCAN_TIMEOUT
        )
        self._discovered_devices = {
            device.mac_address: device for device in discovered_devices
        }
        devices_name = {
            mac: f"{DEFAULT_NAME} {_short_mac(mac)} ({device.ip_address})"
            for mac, device in self._discovered_devices.items()
            if mac not in current_unique_ids and device.ip_address not in current_hosts
        }
        # Check if there is at least one device
        if not devices_name:
            return self.async_abort(reason="no_devices_found")
        return self.async_show_form(
            step_id="pick_device",
            data_schema=probatio.Schema(
                {probatio.Required(CONF_DEVICE): probatio.In(devices_name)}
            ),
        )

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user import a local-integration link or set up a device."""
        return self.async_show_menu(step_id="user", menu_options=["link", "device"])

    async def async_step_link(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Import the WiZ app's "local control for third parties" export link.

        Creates a single home-level entry carrying the udp_signing_key + the
        names/rooms/groups, which the per-bulb entries then consume by MAC.
        """
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                data = await self._async_local_integration().async_import_url(
                    user_input[CONF_URL]
                )
            except LocalIntegrationError:
                errors["base"] = "cannot_fetch"
            else:
                home_id = data.get("home_id")
                await self.async_set_unique_id(f"home_{home_id}")
                # Existing bulb entries must reload to pick up the key/metadata;
                # the home entry's setup then auto-creates the rest (by MAC).
                self._async_reload_bulb_entries()
                self._abort_if_unique_id_configured(
                    updates={CONF_LOCAL_INTEGRATION: True, CONF_HOME_ID: home_id}
                )
                return self.async_create_entry(
                    title=f"WiZ Home ({data.get('home_name') or home_id})",
                    data={CONF_LOCAL_INTEGRATION: True, CONF_HOME_ID: home_id},
                )
        return self.async_show_form(
            step_id="link",
            data_schema=probatio.Schema({probatio.Required(CONF_URL): str}),
            errors=errors,
        )

    def _async_local_integration(self) -> LocalIntegration:
        """Return the shared LocalIntegration, creating it if needed.

        Importing through the shared instance (not a throwaway) updates the
        in-memory key/metadata that already-configured bulb entries read.
        """
        store = self.hass.data.setdefault(DOMAIN, {})
        local = store.get(DATA_LOCAL_INTEGRATION)
        if local is None:
            local = store[DATA_LOCAL_INTEGRATION] = LocalIntegration(self.hass)
        return local

    async def async_step_local_device(
        self, discovery_info: dict[str, Any]
    ) -> ConfigFlowResult:
        """Auto-create a bulb entry from the home export (no confirmation).

        Started as a sub-flow by the home entry's reconcile once a MAC has been
        resolved to an IP; pre-seeded with the user's friendly name.
        """
        mac = normalize_mac(discovery_info["mac_address"])
        await self.async_set_unique_id(mac)
        self._abort_if_unique_id_configured(
            updates={CONF_HOST: discovery_info["ip_address"]}
        )
        name = discovery_info.get("name") or f"{DEFAULT_NAME} {_short_mac(mac)}"
        return self.async_create_entry(
            title=name, data={CONF_HOST: discovery_info["ip_address"]}
        )

    @callback
    def _async_reload_bulb_entries(self) -> None:
        """Reload per-bulb entries so they re-read the signing key/metadata."""
        for entry in self._async_current_entries(include_ignore=False):
            if not entry.data.get(CONF_LOCAL_INTEGRATION):
                self.hass.config_entries.async_schedule_reload(entry.entry_id)

    async def async_step_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle manual host entry / discovered-device pick."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if not (host := user_input[CONF_HOST]):
                return await self.async_step_pick_device()
            bulb_info, errors = await self._async_validate_host(host)
            if bulb_info is not None:
                bulbtype, mac = bulb_info
                await self.async_set_unique_id(mac, raise_on_progress=False)
                self._abort_if_unique_id_configured(
                    updates={CONF_HOST: user_input[CONF_HOST]}
                )
                name = name_from_bulb_type_and_mac(bulbtype, mac)
                return self.async_create_entry(
                    title=name,
                    data=user_input,
                )

        return self.async_show_form(
            step_id="device",
            data_schema=probatio.Schema(
                {probatio.Optional(CONF_HOST, default=""): str}
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reconfiguration of the device IP address (or home link)."""
        reconfigure_entry = self._get_reconfigure_entry()
        if reconfigure_entry.data.get(CONF_LOCAL_INTEGRATION):
            return await self.async_step_reconfigure_link(user_input)
        errors: dict[str, str] = {}
        if user_input is not None:
            bulb_info, errors = await self._async_validate_host(user_input[CONF_HOST])
            if bulb_info is not None:
                await self.async_set_unique_id(bulb_info[1])
                self._abort_if_unique_id_mismatch()
                # The update listener is only registered after a successful setup
                if reconfigure_entry.update_listeners:
                    return self.async_update_and_abort(
                        reconfigure_entry, data_updates=user_input
                    )
                return self.async_update_reload_and_abort(
                    reconfigure_entry, data_updates=user_input
                )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema({probatio.Required(CONF_HOST): str}),
                user_input or reconfigure_entry.data,
            ),
            errors=errors,
        )

    async def async_step_reconfigure_link(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Refresh the home-level export by re-pasting a new link."""
        reconfigure_entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                data = await LocalIntegration(self.hass).async_import_url(
                    user_input[CONF_URL]
                )
            except LocalIntegrationError:
                errors["base"] = "cannot_fetch"
            else:
                await self.async_set_unique_id(f"home_{data.get('home_id')}")
                self._abort_if_unique_id_mismatch()
                self._async_reload_bulb_entries()
                return self.async_update_reload_and_abort(
                    reconfigure_entry,
                    data_updates={CONF_HOME_ID: data.get("home_id")},
                )
        return self.async_show_form(
            step_id="reconfigure_link",
            data_schema=probatio.Schema({probatio.Required(CONF_URL): str}),
            errors=errors,
        )

    async def _async_validate_host(
        self, host: str
    ) -> tuple[tuple[BulbType, str] | None, dict[str, str]]:
        """Connect to the bulb and return its type and MAC, or the errors."""
        if not is_ip_address(host):
            return None, {"base": "no_ip"}
        bulb = wizlight(host)
        try:
            bulbtype = await bulb.get_bulbtype()
            mac = await bulb.getMac()
        except WizLightTimeOutError:
            return None, {"base": "bulb_time_out"}
        except ConnectionRefusedError:
            return None, {"base": "cannot_connect"}
        except WizLightConnectionError:
            return None, {"base": "no_wiz_light"}
        except Exception:
            _LOGGER.exception("Unexpected exception")
            return None, {"base": "unknown"}
        finally:
            await bulb.async_close()
        return (bulbtype, mac), {}
