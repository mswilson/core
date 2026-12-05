"""WiZ Platform integration."""

import asyncio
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
    entity_registry as er,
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
    DEFAULT_NAME,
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
from .utils import _short_mac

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

ISSUE_DEVICES_NOT_FOUND = "devices_not_found"

# Pilot fields that change on every heartbeat but are not rendered state; a push
# that only touches these should not re-notify entities.
_VOLATILE_PILOT_FIELDS = frozenset({"ts", "sigTs", "rssi", "mqttCd", "src", "devices"})


async def async_setup(hass: HomeAssistant, hass_config: ConfigType) -> bool:
    """Set up the wiz integration."""
    # Load the local-integration export (udp_signing_key + names/rooms/groups)
    # before any entry sets up, so entries can read it by MAC.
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


async def _async_setup_bulb(
    hass: HomeAssistant,
    entry: WizConfigEntry,
    ip_address: str,
    *,
    signing_key: str | None,
    expected_mac: str | None,
    name: str,
) -> WizData:
    """Connect to a single bulb and return its runtime data.

    Raises ConfigEntryNotReady if the bulb is unreachable or the wrong device;
    the home entry catches this per bulb (skip), a standalone entry lets it
    propagate (retry).
    """
    _LOGGER.debug("Get bulb with IP: %s", ip_address)
    bulb = wizlight(ip_address, signing_key=signing_key)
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

    if expected_mac is not None and bulb.mac != expected_mac:
        # The IP now belongs to a different WiZ device; skip until it is back.
        await bulb.async_close()
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="unexpected_device",
            translation_placeholders={
                "mac": str(bulb.mac),
                "ip_address": ip_address,
                "expected_mac": str(expected_mac),
            },
        )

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

    last_significant: dict[str, Any] | None = None

    @callback
    def _async_push_update(states: list[PilotParser | None]) -> None:
        """Receive a push update.

        Bulbs heartbeat continuously; only notify entities when the rendered
        state actually changes, so a home of dozens of bulbs does not churn the
        event loop (and jitter command sends) on every keep-alive.
        """
        nonlocal last_significant
        state = states[0] if states else None
        if state is None:
            return
        if state.get_source() in OCCUPANCY_SOURCES:
            async_dispatcher_send(hass, SIGNAL_WIZ_PIR.format(bulb.mac))
        significant = {
            key: value
            for key, value in state.pilotResult.items()
            if key not in _VOLATILE_PILOT_FIELDS
        }
        if significant == last_significant:
            return
        last_significant = significant
        _LOGGER.debug("%s: state changed: %s", bulb.mac, state.pilotResult)
        coordinator.async_set_updated_data(coordinator.data)

    await bulb.start_push(_async_push_update)
    bulb.set_discovery_callback(lambda bulb: async_trigger_discovery(hass, [bulb]))

    return WizData(coordinator=coordinator, bulb=bulb, scenes=scenes, name=name)


async def async_setup_entry(hass: HomeAssistant, entry: WizConfigEntry) -> None:
    """Set up the wiz integration from a config entry."""
    local: LocalIntegration = hass.data[DOMAIN][DATA_LOCAL_INTEGRATION]

    if entry.data.get(CONF_LOCAL_INTEGRATION):
        await _async_setup_home_entry(hass, entry, local)
    else:
        await _async_setup_device_entry(hass, entry, local)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))


async def _async_setup_device_entry(
    hass: HomeAssistant, entry: WizConfigEntry, local: LocalIntegration
) -> None:
    """Set up a standalone single-device entry (IP / discovery)."""
    wiz_data = await _async_setup_bulb(
        hass,
        entry,
        entry.data[CONF_HOST],
        signing_key=local.signing_key,
        expected_mac=entry.unique_id,
        name=entry.title,
    )
    # Apply the user's friendly name from the export, if this bulb is in one.
    meta = local.device_meta(wiz_data.bulb.mac)
    if meta.get("name") and entry.title != meta["name"]:
        hass.config_entries.async_update_entry(entry, title=meta["name"])
        wiz_data.name = meta["name"]

    entry.runtime_data = [wiz_data]
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _async_apply_local_metadata(hass, entry, wiz_data.bulb.mac, meta)


async def _async_setup_home_entry(
    hass: HomeAssistant, entry: WizConfigEntry, local: LocalIntegration
) -> None:
    """Set up an imported home as a hub owning all its bulbs."""
    await local.async_load()  # keep the in-memory copy in sync with the store
    home_id = entry.data[CONF_HOME_ID]

    # One-time move of any pre-existing per-bulb entries into this hub entry,
    # preserving their device and entity ids.
    await _async_migrate_per_bulb_entries(hass, entry, local)

    # A regular device (not a service) so the frontend renders it as a hub with
    # the bulbs nested under it, like other bridge devices.
    hub_device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"home_{home_id}")},
        name=entry.title,
        manufacturer="WiZ",
        model="Home",
    )

    wanted = list(local.devices)
    resolved = await async_resolve_macs(hass, wanted) if wanted else {}

    async def _try(mac: str, ip_address: str) -> WizData | None:
        try:
            return await _async_setup_bulb(
                hass,
                entry,
                ip_address,
                signing_key=local.signing_key,
                expected_mac=mac,
                name=local.device_meta(mac).get("name")
                or f"{DEFAULT_NAME} {_short_mac(mac)}",
            )
        except ConfigEntryNotReady:
            return None

    results = await asyncio.gather(
        *(_try(mac, ip_address) for mac, ip_address in resolved.items())
    )
    entry.runtime_data = [wiz_data for wiz_data in results if wiz_data is not None]

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    for wiz_data in entry.runtime_data:
        _async_apply_local_metadata(
            hass,
            entry,
            wiz_data.bulb.mac,
            local.device_meta(wiz_data.bulb.mac),
            via_device_id=hub_device.id,
        )

    # Any imported device we could not set up (offline / not found) -> repair.
    set_up = {wiz_data.bulb.mac for wiz_data in entry.runtime_data}
    missing = [mac for mac in wanted if mac not in set_up]
    if missing:
        ir.async_create_issue(
            hass,
            DOMAIN,
            ISSUE_DEVICES_NOT_FOUND,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_DEVICES_NOT_FOUND,
            translation_placeholders={"count": str(len(missing))},
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_DEVICES_NOT_FOUND)


async def _async_migrate_per_bulb_entries(
    hass: HomeAssistant, entry: WizConfigEntry, local: LocalIntegration
) -> None:
    """Reparent legacy per-bulb entries of this home into the hub entry.

    Older versions created one config entry per imported bulb. Move their
    devices and entities to the home entry (preserving ids/customizations),
    then remove the now-empty per-bulb entries.
    """
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    for bulb_entry in list(hass.config_entries.async_entries(DOMAIN)):
        if bulb_entry.data.get(CONF_LOCAL_INTEGRATION):
            continue
        if bulb_entry.unique_id not in local.devices:
            continue
        for reg_entry in er.async_entries_for_config_entry(
            ent_reg, bulb_entry.entry_id
        ):
            ent_reg.async_update_entity(
                reg_entry.entity_id, config_entry_id=entry.entry_id
            )
        for device in dr.async_entries_for_config_entry(dev_reg, bulb_entry.entry_id):
            try:
                dev_reg.async_update_device(
                    device.id, new_config_entry_id=entry.entry_id
                )
            except dr.DeviceConnectionCollisionError:
                # The home entry already owns a device for this MAC (a leftover
                # from a partial earlier migration); the per-bulb one is a
                # duplicate, so drop it.
                dev_reg.async_remove_device(device.id)
        await hass.config_entries.async_remove(bulb_entry.entry_id)


@callback
def _async_apply_local_metadata(
    hass: HomeAssistant,
    entry: WizConfigEntry,
    mac: str,
    meta: dict[str, Any],
    via_device_id: str | None = None,
) -> None:
    """Place a bulb's device in its WiZ room (Area), group (Label) and home.

    Only sets Area/Label values that are unset, so a user's manual choice is
    kept; ``via_device_id`` nests the device under its home hub device.
    """
    if not meta and via_device_id is None:
        return
    dev_reg = dr.async_get(hass)
    device = dev_reg.async_get_device_by_connection(
        (dr.CONNECTION_NETWORK_MAC, mac), entry.entry_id
    )
    if device is None:
        return
    updates: dict[str, Any] = {}

    if (room := meta.get("room")) and device.area_id is None:
        area_reg = ar.async_get(hass)
        area = area_reg.async_get_area_by_name(room) or area_reg.async_create(room)
        updates["area_id"] = area.id

    if group := meta.get("group"):
        label_id = _ensure_label(lr.async_get(hass), group)
        if label_id not in device.labels:
            updates["labels"] = set(device.labels) | {label_id}

    if via_device_id is not None and device.via_device_id != via_device_id:
        updates["via_device_id"] = via_device_id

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
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
    for wiz_data in entry.runtime_data:
        await wiz_data.bulb.async_close()
