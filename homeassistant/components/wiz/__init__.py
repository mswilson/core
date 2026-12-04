"""WiZ Platform integration."""

import logging
from typing import Any

from pywizlight import PilotParser, wizlight

from homeassistant.const import CONF_HOST, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import (
    area_registry as ar,
    config_validation as cv,
    device_registry as dr,
    issue_registry as ir,
    label_registry as lr,
)
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_HOME_ID,
    CONF_LOCAL_INTEGRATION,
    DATA_LOCAL_INTEGRATION,
    DISCOVER_SCAN_TIMEOUT,
    DISCOVERY_INTERVAL,
    DOMAIN,
    OCCUPANCY_SOURCES,
    SIGNAL_WIZ_PIR,
    WIZ_CONNECT_EXCEPTIONS,
)
from .coordinator import (
    WizConfigEntry,
    WizCoordinator,
    WizData,
    async_report_signing_error,
)
from .discovery import (
    async_discover_devices,
    async_resolve_macs,
    async_trigger_discovery,
)
from .local_integration import LocalIntegration

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.FAN,
    Platform.LIGHT,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, hass_config: ConfigType) -> bool:
    """Set up the wiz integration."""
    # Load the local-integration export (udp_signing_key + names/rooms/groups)
    # before any entry sets up, so per-bulb entries can read it by MAC.
    local = LocalIntegration(hass)
    await local.async_load()
    hass.data.setdefault(DOMAIN, {})[DATA_LOCAL_INTEGRATION] = local

    async def _async_discovery(*_: Any) -> None:
        async_trigger_discovery(
            hass, await async_discover_devices(hass, DISCOVER_SCAN_TIMEOUT)
        )

    hass.async_create_background_task(_async_discovery(), "wiz-discovery")
    async_track_time_interval(
        hass, _async_discovery, DISCOVERY_INTERVAL, cancel_on_shutdown=True
    )
    return True


async def _async_update_listener(hass: HomeAssistant, entry: WizConfigEntry) -> None:
    """Handle options update."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(hass: HomeAssistant, entry: WizConfigEntry) -> None:
    """Set up the wiz integration from a config entry."""
    if entry.data.get(CONF_LOCAL_INTEGRATION):
        # Home-level entry: a hub device the imported bulbs are nested under
        # (via_device), holding the key + metadata the per-bulb entries read.
        # On setup (and every reload) reconcile the imported device list against
        # configured entries, auto-creating any missing bulb we can find on the
        # LAN. Reconcile runs in the background so the home entry sets up fast.
        # A regular device (not a service) so the frontend renders it as a hub
        # with the imported bulbs nested under it, like other bridge devices.
        home_device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, f"home_{entry.data[CONF_HOME_ID]}")},
            name=entry.title,
            manufacturer="WiZ",
            model="Home",
        )
        # Nest any bulbs that were set up before this hub device existed.
        _async_link_home_bulbs(hass, home_device.id)
        entry.async_create_background_task(
            hass,
            _async_reconcile_local_devices(hass, entry),
            "wiz-local-reconcile",
        )
        return

    local: LocalIntegration = hass.data[DOMAIN][DATA_LOCAL_INTEGRATION]
    ip_address = entry.data[CONF_HOST]
    _LOGGER.debug("Get bulb with IP: %s", ip_address)
    bulb = wizlight(ip_address, signing_key=local.signing_key)
    try:
        scenes = await bulb.getSupportedScenes()
        await bulb.getMac()
    except WIZ_CONNECT_EXCEPTIONS as err:
        await bulb.async_close()
        # A home that only allows verified control may reject even reads when
        # we can't sign them; surface a repair alongside the retry.
        async_report_signing_error(hass, err)
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
            translation_placeholders={"ip_address": ip_address},
        ) from err

    if bulb.mac != entry.unique_id:
        # The ip address of the bulb has changed and its likely offline
        # and another WiZ device has taken the IP. Avoid setting up
        # since its the wrong device. As soon as the device comes back
        # online the ip will get updated and setup will proceed.
        await bulb.async_close()
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="unexpected_device",
            translation_placeholders={
                "mac": str(bulb.mac),
                "ip_address": ip_address,
                "expected_mac": str(entry.unique_id),
            },
        )

    # Apply the user's friendly name from the local-integration export.
    meta = local.device_meta(bulb.mac)
    if meta.get("name") and entry.title != meta["name"]:
        hass.config_entries.async_update_entry(entry, title=meta["name"])

    coordinator = WizCoordinator(hass, entry, bulb)

    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryNotReady:
        await bulb.async_close()
        raise

    async def _async_shutdown_on_stop(event: Event) -> None:
        await bulb.async_close()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_shutdown_on_stop)
    )

    @callback
    def _async_push_update(states: list[PilotParser | None]) -> None:
        """Receive a push update."""
        _LOGGER.debug(
            "%s: Got push update: %s",
            bulb.mac,
            [state.pilotResult if state else None for state in states],
        )
        coordinator.async_set_updated_data(coordinator.data)
        if (state := states[0] if states else None) and (
            state.get_source() in OCCUPANCY_SOURCES
        ):
            async_dispatcher_send(hass, SIGNAL_WIZ_PIR.format(bulb.mac))

    await bulb.start_push(_async_push_update)
    bulb.set_discovery_callback(lambda bulb: async_trigger_discovery(hass, [bulb]))

    entry.runtime_data = WizData(coordinator=coordinator, bulb=bulb, scenes=scenes)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Apply room -> Area and group -> Label from the export (device now exists).
    _async_apply_local_metadata(hass, entry, meta)

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))


ISSUE_DEVICES_NOT_FOUND = "devices_not_found"


async def _async_reconcile_local_devices(
    hass: HomeAssistant, entry: WizConfigEntry
) -> None:
    """Auto-create bulb entries for imported devices found on the LAN.

    Compares the imported device list (by MAC) against configured bulb
    entries, resolves each missing MAC to an IP (broadcast + unicast sweep),
    and spawns a ``local_device`` sub-flow per found bulb. Devices the network
    scan could not find are surfaced as a repair issue.
    """
    local: LocalIntegration = hass.data[DOMAIN][DATA_LOCAL_INTEGRATION]
    await local.async_load()  # keep the in-memory copy in sync with the store
    wanted_macs = list(local.devices)
    if not wanted_macs:
        return

    configured = {
        config_entry.unique_id
        for config_entry in hass.config_entries.async_entries(DOMAIN)
        if not config_entry.data.get(CONF_LOCAL_INTEGRATION)
    }
    missing_macs = [mac for mac in wanted_macs if mac not in configured]
    if not missing_macs:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_DEVICES_NOT_FOUND)
        return

    resolved = await async_resolve_macs(hass, missing_macs)
    for mac, ip_address in resolved.items():
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": "local_device"},
                data={
                    "mac_address": mac,
                    "ip_address": ip_address,
                    "name": local.device_meta(mac).get("name"),
                },
            )
        )

    unresolved = [mac for mac in missing_macs if mac not in resolved]
    if unresolved:
        ir.async_create_issue(
            hass,
            DOMAIN,
            ISSUE_DEVICES_NOT_FOUND,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_DEVICES_NOT_FOUND,
            translation_placeholders={"count": str(len(unresolved))},
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_DEVICES_NOT_FOUND)


@callback
def _async_home_device_id(hass: HomeAssistant, home_id: Any) -> str | None:
    """Return the device id of the home hub, if its entry is set up."""
    if home_id is None:
        return None
    dev_reg = dr.async_get(hass)
    for home_entry in hass.config_entries.async_entries(DOMAIN):
        if (
            home_entry.data.get(CONF_LOCAL_INTEGRATION)
            and home_entry.data.get(CONF_HOME_ID) == home_id
        ):
            device = dev_reg.async_get_device_by_identifier(
                (DOMAIN, f"home_{home_id}"), home_entry.entry_id
            )
            return device.id if device else None
    return None


@callback
def _async_link_home_bulbs(hass: HomeAssistant, home_device_id: str) -> None:
    """Nest already-configured bulbs of this home under the hub device."""
    local: LocalIntegration = hass.data[DOMAIN][DATA_LOCAL_INTEGRATION]
    dev_reg = dr.async_get(hass)
    for bulb_entry in hass.config_entries.async_entries(DOMAIN):
        if bulb_entry.data.get(CONF_LOCAL_INTEGRATION):
            continue
        if bulb_entry.unique_id not in local.devices:
            continue
        device = dev_reg.async_get_device_by_connection(
            (dr.CONNECTION_NETWORK_MAC, bulb_entry.unique_id), bulb_entry.entry_id
        )
        if device and device.via_device_id != home_device_id:
            dev_reg.async_update_device(device.id, via_device_id=home_device_id)


@callback
def _async_apply_local_metadata(
    hass: HomeAssistant, entry: WizConfigEntry, meta: dict[str, Any]
) -> None:
    """Place the bulb's device in its WiZ room (Area), group (Label) and home.

    Only sets Area/Label values that are unset, so a user's manual choice is
    kept; the device is also nested under its imported home hub device.
    """
    dev_reg = dr.async_get(hass)
    devices = dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
    if not devices:
        return
    device = devices[0]
    updates: dict[str, Any] = {}

    if (room := meta.get("room")) and device.area_id is None:
        area_reg = ar.async_get(hass)
        area = area_reg.async_get_area_by_name(room) or area_reg.async_create(room)
        updates["area_id"] = area.id

    if group := meta.get("group"):
        label_id = _ensure_label(lr.async_get(hass), group)
        if label_id not in device.labels:
            updates["labels"] = set(device.labels) | {label_id}

    if meta:
        local: LocalIntegration = hass.data[DOMAIN][DATA_LOCAL_INTEGRATION]
        home_device_id = _async_home_device_id(hass, local.data.get("home_id"))
        if home_device_id and device.via_device_id != home_device_id:
            updates["via_device_id"] = home_device_id

    if updates:
        dev_reg.async_update_device(device.id, **updates)


def _ensure_label(reg: lr.LabelRegistry, name: str) -> str:
    """Resolve (creating if needed) a label by name, returning its id."""
    getter = getattr(reg, "async_get_label_by_name", None)
    label = (
        getter(name)
        if getter
        else next((lbl for lbl in reg.async_list_labels() if lbl.name == name), None)
    )
    if label is None:
        label = reg.async_create(name)
    return label.label_id


async def async_unload_entry(hass: HomeAssistant, entry: WizConfigEntry) -> None:
    """Unload a config entry."""
    if entry.data.get(CONF_LOCAL_INTEGRATION):
        # Home-level entry has no platforms/bulb to tear down.
        return
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
    await entry.runtime_data.bulb.async_close()
