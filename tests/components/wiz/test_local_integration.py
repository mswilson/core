"""Test the WiZ local-integration home export ingest."""

import pytest
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from homeassistant.components.wiz.local_integration import (
    LocalIntegration,
    LocalIntegrationError,
    normalize_mac,
)
from homeassistant.core import HomeAssistant

from . import FAKE_EXPORT, FAKE_EXPORT_URL, FAKE_SIGNING_KEY


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("A8:BB:50:11:11:11", "a8bb50111111"),
        ("a8bb50111111", "a8bb50111111"),
        ("A8-BB-50-11-11-11", "a8bb50111111"),
        ("", ""),
        (None, ""),
    ],
)
def test_normalize_mac(raw: str | None, expected: str) -> None:
    """MACs are lowercased and stripped of separators."""
    assert normalize_mac(raw) == expected


async def test_import_parses_and_persists(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A fetched export yields the signing key and per-MAC metadata."""
    aioclient_mock.get(FAKE_EXPORT_URL, json=FAKE_EXPORT)
    local = LocalIntegration(hass)
    await local.async_import_url(FAKE_EXPORT_URL)

    assert local.signing_key == FAKE_SIGNING_KEY
    assert set(local.devices) == {"a8bb50111111", "a8bb50222222"}
    # room and group names resolve; separators in the lookup MAC are ignored
    assert local.device_meta("A8:BB:50:11:11:11") == {
        "name": "Counter Left",
        "room": "Kitchen",
        "group": "Counter",
    }
    # a device with no group resolves group to None
    assert local.device_meta("a8bb50222222")["group"] is None
    # unknown MAC -> empty metadata
    assert local.device_meta("ffffffffffff") == {}

    # the parsed export is persisted; a fresh instance loads the same data
    reloaded = LocalIntegration(hass)
    await reloaded.async_load()
    assert reloaded.signing_key == FAKE_SIGNING_KEY
    assert set(reloaded.devices) == {"a8bb50111111", "a8bb50222222"}


@pytest.mark.parametrize(
    "mock",
    [
        {"status": 404},
        {"status": 500},
        {"json": {"not": "an export"}},
    ],
)
async def test_import_errors(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock: dict
) -> None:
    """A link that cannot be fetched or is not an export raises."""
    aioclient_mock.get(FAKE_EXPORT_URL, **mock)
    local = LocalIntegration(hass)
    with pytest.raises(LocalIntegrationError):
        await local.async_import_url(FAKE_EXPORT_URL)
    assert local.signing_key is None
