"""WiZ integration switch platform."""

from typing import Any, override

from pywizlight import PilotBuilder
from pywizlight.bulblibrary import BulbClass

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import WizConfigEntry, WizData
from .entity import WizToggleEntity, wiz_exception_handler


async def async_setup_entry(
    hass: HomeAssistant,
    entry: WizConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the WiZ switch platform."""
    async_add_entities(
        WizSocketEntity(wiz_data, wiz_data.name)
        for wiz_data in entry.runtime_data
        if wiz_data.bulb.bulbtype.bulb_type == BulbClass.SOCKET
    )


class WizSocketEntity(WizToggleEntity, SwitchEntity):
    """Representation of a WiZ socket."""

    _attr_name = None

    def __init__(self, wiz_data: WizData, name: str) -> None:
        """Initialize a WiZ socket."""
        super().__init__(wiz_data, name)
        self._async_update_attrs()

    @override
    @wiz_exception_handler
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Instruct the socket to turn on."""
        await self._device.turn_on(PilotBuilder())
        self._attr_is_on = True
        self.async_write_ha_state()
