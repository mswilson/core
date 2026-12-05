"""Diagnostics support for WiZ."""

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .coordinator import WizConfigEntry

TO_REDACT = {"roomId", "homeId"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: WizConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    return {
        "entry": {
            "title": entry.title,
            "data": dict(entry.data),
        },
        "data": [
            async_redact_data(wiz_data.bulb.diagnostics, TO_REDACT)
            for wiz_data in entry.runtime_data
        ],
    }
