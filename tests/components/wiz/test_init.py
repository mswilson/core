"""Tests for wiz integration."""

import datetime as dt
from unittest.mock import AsyncMock, patch

from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker
from pywizlight.exceptions import WizLightConnectionError

from homeassistant.components.wiz.const import (
    CONF_HOME_ID,
    CONF_LOCAL_INTEGRATION,
    DOMAIN,
    ISSUE_SIGNING_REQUIRED,
)
from homeassistant.components.wiz.coordinator import (
    async_clear_signing_issue,
    async_report_signing_error,
)
from homeassistant.components.wiz.local_integration import LocalIntegration
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_HOST,
    EVENT_HOMEASSISTANT_STOP,
    EntityStateAttribute,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.util.dt import utcnow

from . import (
    FAKE_DIMMABLE_BULB,
    FAKE_EXPORT_URL,
    FAKE_IP,
    FAKE_MAC,
    FAKE_SIGNING_KEY,
    FAKE_SOCKET,
    _mocked_wizlight,
    _patch_discovery,
    _patch_wizlight,
    async_setup_integration,
)


async def test_setup_retry(hass: HomeAssistant) -> None:
    """Test setup is retried on error."""
    bulb = _mocked_wizlight(None, None, FAKE_SOCKET)
    bulb.getMac = AsyncMock(side_effect=OSError)
    _, entry = await async_setup_integration(hass, wizlight=bulb)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    bulb.getMac = AsyncMock(return_value=FAKE_MAC)

    with _patch_discovery(), _patch_wizlight(device=bulb):
        await hass.async_block_till_done(wait_background_tasks=True)
        async_fire_time_changed(hass, utcnow() + dt.timedelta(minutes=15))
        await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.LOADED


async def test_cleanup_on_shutdown(hass: HomeAssistant) -> None:
    """Test the socket is cleaned up on shutdown."""
    bulb = _mocked_wizlight(None, None, FAKE_SOCKET)
    _, entry = await async_setup_integration(hass, wizlight=bulb)
    assert entry.state is ConfigEntryState.LOADED
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done(wait_background_tasks=True)
    bulb.async_close.assert_called_once()


async def test_cleanup_on_failed_first_update(hass: HomeAssistant) -> None:
    """Test the socket is cleaned up on failed first update."""
    bulb = _mocked_wizlight(None, None, FAKE_SOCKET)
    bulb.updateState = AsyncMock(side_effect=OSError)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=FAKE_MAC,
        data={CONF_HOST: FAKE_IP},
    )
    entry.add_to_hass(hass)
    with (
        patch("homeassistant.components.wiz.discovery.find_wizlights", return_value=[]),
        _patch_wizlight(device=bulb),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    bulb.async_close.assert_called_once()


async def test_wrong_device_now_has_our_ip(hass: HomeAssistant) -> None:
    """Test setup is retried when the wrong device is found."""
    bulb = _mocked_wizlight(None, None, FAKE_SOCKET)
    bulb.mac = "dddddddddddd"
    _, entry = await async_setup_integration(hass, wizlight=bulb)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    # Each retry creates a new bulb, so every attempt must close its socket
    assert bulb.async_close.call_count == bulb.getMac.call_count

    with _patch_wizlight():
        await hass.async_block_till_done(wait_background_tasks=True)


async def test_reload_on_title_change(hass: HomeAssistant) -> None:
    """Test the integration gets reloaded when the title is updated."""
    bulb = _mocked_wizlight(None, None, FAKE_SOCKET)
    _, entry = await async_setup_integration(hass, wizlight=bulb)
    assert entry.state is ConfigEntryState.LOADED
    await hass.async_block_till_done(wait_background_tasks=True)

    with _patch_discovery(), _patch_wizlight(device=bulb):
        hass.config_entries.async_update_entry(entry, title="Shop Switch")
        assert entry.title == "Shop Switch"
        await hass.async_block_till_done(wait_background_tasks=True)

    assert (
        hass.states.get("switch.mock_title").attributes[
            EntityStateAttribute.FRIENDLY_NAME
        ]
        == "Shop Switch"
    )


def _home_export(*macs: str) -> dict:
    """Build a minimal home export owning the given MACs."""
    return {
        "name": "Test Home",
        "home_id": 777,
        "udp_signing_key": FAKE_SIGNING_KEY,
        "rooms": [{"room_id": 1, "name": "Den"}],
        "groups": [],
        "devices": [
            {
                "room_id": 1,
                "group_id": None,
                "name": f"Bulb {mac[-4:]}",
                "mac_address": mac,
            }
            for mac in macs
        ],
    }


async def _setup_home(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """Import the export and set up the home hub entry with one reachable bulb."""
    home = MockConfigEntry(
        domain=DOMAIN,
        unique_id="home_777",
        data={CONF_LOCAL_INTEGRATION: True, CONF_HOME_ID: 777},
    )
    home.add_to_hass(hass)
    bulb = _mocked_wizlight(None, None, FAKE_DIMMABLE_BULB)
    with (
        _patch_wizlight(device=bulb),
        patch("homeassistant.components.wiz.discovery.find_wizlights", return_value=[]),
        patch(
            "homeassistant.components.wiz.async_resolve_macs",
            return_value={FAKE_MAC: FAKE_IP},
        ),
    ):
        await LocalIntegration(hass).async_import_url(FAKE_EXPORT_URL)
        await hass.config_entries.async_setup(home.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)


async def test_home_entry_owns_bulbs(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A home entry owns its bulbs as devices nested under the hub (no sub-entries)."""
    # One reachable bulb (FAKE_MAC) and one offline device.
    aioclient_mock.get(FAKE_EXPORT_URL, json=_home_export(FAKE_MAC, "ffffffffffff"))
    await _setup_home(hass, aioclient_mock)

    # The home entry is the only config entry; it owns everything.
    entries = hass.config_entries.async_entries(DOMAIN)
    assert len(entries) == 1
    home = entries[0]

    dev_reg = dr.async_get(hass)
    hub = dev_reg.async_get_device_by_identifier((DOMAIN, "home_777"), home.entry_id)
    assert hub is not None
    bulb_device = dev_reg.async_get_device_by_connection(
        (dr.CONNECTION_NETWORK_MAC, FAKE_MAC), home.entry_id
    )
    assert bulb_device is not None
    assert bulb_device.via_device_id == hub.id

    # The bulb's entities belong to the home entry.
    ent_reg = er.async_get(hass)
    assert ent_reg.async_get_entity_id("light", DOMAIN, FAKE_MAC) is not None

    # The offline device is surfaced as a repair.
    assert ir.async_get(hass).async_get_issue(DOMAIN, "devices_not_found") is not None


async def test_migrate_per_bulb_entry(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A legacy per-bulb entry is reparented into the home hub, preserving ids."""
    aioclient_mock.get(FAKE_EXPORT_URL, json=_home_export(FAKE_MAC))

    # Legacy per-bulb entry with an existing device + light entity.
    legacy = MockConfigEntry(
        domain=DOMAIN, unique_id=FAKE_MAC, data={CONF_HOST: FAKE_IP}, title="Den Lamp"
    )
    legacy.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    legacy_device = dev_reg.async_get_or_create(
        config_entry_id=legacy.entry_id,
        connections={(dr.CONNECTION_NETWORK_MAC, FAKE_MAC)},
        name="Den Lamp",
    )
    legacy_entity = ent_reg.async_get_or_create(
        "light", DOMAIN, FAKE_MAC, config_entry=legacy, device_id=legacy_device.id
    )
    device_id = legacy_device.id
    entity_id = legacy_entity.entity_id

    await _setup_home(hass, aioclient_mock)

    # The legacy entry is gone; the home entry is the only one left.
    entries = hass.config_entries.async_entries(DOMAIN)
    assert len(entries) == 1
    home = entries[0]
    assert home.data.get(CONF_LOCAL_INTEGRATION)

    # Device and entity are preserved (same ids), now owned by the home entry.
    migrated = dev_reg.async_get_device_by_connection(
        (dr.CONNECTION_NETWORK_MAC, FAKE_MAC), home.entry_id
    )
    assert migrated is not None
    assert migrated.id == device_id
    assert migrated.config_entry_id == home.entry_id
    assert ent_reg.async_get(entity_id) is not None
    assert ent_reg.async_get(entity_id).config_entry_id == home.entry_id


def _signing_error(code: int) -> WizLightConnectionError:
    """Build the error pywizlight raises for a signing rejection."""
    return WizLightConnectionError(
        f"Error recieved: {{'code': {code}, 'message': 'Security error'}}"
    )


async def test_signing_error_detection(hass: HomeAssistant) -> None:
    """The helper raises a repair only for signing rejections, and clears it."""
    reg = ir.async_get(hass)

    # A normal error is not a signing rejection.
    assert async_report_signing_error(hass, OSError("boom")) is False
    assert reg.async_get_issue(DOMAIN, ISSUE_SIGNING_REQUIRED) is None

    # -32602 (unsigned) and -32605 (bad signature) are.
    assert async_report_signing_error(hass, _signing_error(-32602)) is True
    assert reg.async_get_issue(DOMAIN, ISSUE_SIGNING_REQUIRED) is not None

    async_clear_signing_issue(hass)
    assert reg.async_get_issue(DOMAIN, ISSUE_SIGNING_REQUIRED) is None


async def test_signing_required_repair_on_control(hass: HomeAssistant) -> None:
    """A bulb rejecting commands for lack of a signature raises the repair."""
    bulb = _mocked_wizlight(None, None, FAKE_SOCKET)
    bulb.updateState = AsyncMock(side_effect=_signing_error(-32605))
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=FAKE_MAC, data={CONF_HOST: FAKE_IP}
    )
    entry.add_to_hass(hass)
    with (
        patch("homeassistant.components.wiz.discovery.find_wizlights", return_value=[]),
        _patch_wizlight(device=bulb),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_SIGNING_REQUIRED) is not None
    )
