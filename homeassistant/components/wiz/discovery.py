"""The wiz integration discovery."""

import asyncio
from dataclasses import asdict
import ipaddress
import logging

from pywizlight import wizlight
from pywizlight.discovery import DiscoveredBulb, find_wizlights

from homeassistant import config_entries
from homeassistant.components import network
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import discovery_flow

from .const import DISCOVER_SCAN_TIMEOUT, DOMAIN
from .local_integration import normalize_mac

_LOGGER = logging.getLogger(__name__)

# Bound the unicast fallback sweep so we never walk an enormous subnet.
SWEEP_MAX_HOSTS = 1024
SWEEP_CONCURRENCY = 64
SWEEP_HOST_TIMEOUT = 2.0


async def async_discover_devices(
    hass: HomeAssistant, timeout: int
) -> list[DiscoveredBulb]:
    """Discover wiz devices."""
    broadcast_addrs = await network.async_get_ipv4_broadcast_addresses(hass)
    targets = [str(address) for address in broadcast_addrs]
    combined_discoveries: dict[str, DiscoveredBulb] = {}
    for idx, discovered in enumerate(
        await asyncio.gather(
            *[find_wizlights(timeout, address) for address in targets],
            return_exceptions=True,
        )
    ):
        if isinstance(discovered, Exception):
            _LOGGER.debug("Scanning %s failed with error: %s", targets[idx], discovered)
            continue
        if isinstance(discovered, BaseException):
            raise discovered from None
        for device in discovered:
            assert isinstance(device, DiscoveredBulb)
            combined_discoveries[device.ip_address] = device

    return list(combined_discoveries.values())


async def async_resolve_macs(
    hass: HomeAssistant,
    wanted_macs: list[str],
    *,
    timeout: int = DISCOVER_SCAN_TIMEOUT,
    sweep: bool = True,
) -> dict[str, str]:
    """Map each wanted MAC to its current IP on the LAN.

    Tries broadcast discovery first; for any MAC that broadcast did not find
    (common on APs that drop station broadcast), falls back to a bounded
    unicast getPilot sweep of the local subnet(s). Returns {normalized_mac: ip}.
    """
    wanted = {normalize_mac(m) for m in wanted_macs if m}
    found: dict[str, str] = {}
    for device in await async_discover_devices(hass, timeout):
        mac = normalize_mac(device.mac_address)
        if mac in wanted and mac not in found:
            found[mac] = device.ip_address

    missing = wanted - set(found)
    if sweep and missing:
        found.update(await _async_unicast_sweep(hass, missing))
    return found


async def _async_unicast_sweep(
    hass: HomeAssistant, wanted_macs: set[str]
) -> dict[str, str]:
    """Probe every host on the local /24(s) with getPilot, match by MAC."""
    hosts: list[str] = []
    for adapter in await network.async_get_adapters(hass):
        if not adapter["enabled"]:
            continue
        for ip4 in adapter["ipv4"]:
            try:
                net = ipaddress.ip_network(
                    f"{ip4['address']}/{ip4['network_prefix']}", strict=False
                )
            except ValueError:
                continue
            if net.num_addresses > SWEEP_MAX_HOSTS:
                _LOGGER.debug("Skipping unicast sweep of large subnet %s", net)
                continue
            hosts.extend(str(host) for host in net.hosts())

    found: dict[str, str] = {}
    sem = asyncio.Semaphore(SWEEP_CONCURRENCY)

    async def _probe(ip: str) -> None:
        async with sem:
            bulb = wizlight(ip)
            try:
                mac = await asyncio.wait_for(bulb.getMac(), SWEEP_HOST_TIMEOUT)
            except Exception:  # noqa: BLE001 — offline/non-wiz host, just skip
                return
            finally:
                await bulb.async_close()
        norm = normalize_mac(mac or "")
        if norm in wanted_macs:
            found[norm] = ip

    await asyncio.gather(
        *(_probe(ip) for ip in dict.fromkeys(hosts)), return_exceptions=True
    )
    return found


@callback
def async_trigger_discovery(
    hass: HomeAssistant,
    discovered_devices: list[DiscoveredBulb],
) -> None:
    """Trigger config flows for discovered devices."""
    for device in discovered_devices:
        discovery_flow.async_create_flow(
            hass,
            DOMAIN,
            context={"source": config_entries.SOURCE_INTEGRATION_DISCOVERY},
            data=asdict(device),
        )
