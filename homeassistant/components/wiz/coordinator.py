"""DataUpdateCoordinator for the WiZ Platform integration."""

from dataclasses import dataclass
from datetime import timedelta
import logging
from typing import override

from pywizlight import wizlight
from pywizlight.exceptions import WizLightConnectionError

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN, ISSUE_SIGNING_REQUIRED, SIGNING_ERROR_CODES, WIZ_EXCEPTIONS

_LOGGER = logging.getLogger(__name__)

REQUEST_REFRESH_DELAY = 0.35


@callback
def async_report_signing_error(hass: HomeAssistant, err: Exception) -> bool:
    """Raise a repair if ``err`` is a "home requires signed control" rejection.

    Firmware returns -32602 (unsigned) or -32605 (bad signature) when the
    home's security level only allows verified local control. Returns whether
    the error was such a rejection.
    """
    if not isinstance(err, WizLightConnectionError) or not any(
        str(code) in str(err) for code in SIGNING_ERROR_CODES
    ):
        return False
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_SIGNING_REQUIRED,
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_SIGNING_REQUIRED,
    )
    return True


@callback
def async_clear_signing_issue(hass: HomeAssistant) -> None:
    """Clear the signing repair once signed/allowed control works again."""
    ir.async_delete_issue(hass, DOMAIN, ISSUE_SIGNING_REQUIRED)


# A config entry owns one bulb (standalone IP/discovery setup) or many bulbs
# (an imported home that acts as a hub); its runtime data is one WizData each.
type WizConfigEntry = ConfigEntry[list[WizData]]


@dataclass
class WizData:
    """Data for a single WiZ bulb."""

    coordinator: WizCoordinator
    bulb: wizlight
    scenes: list
    name: str


class WizCoordinator(DataUpdateCoordinator[float | None]):
    """Class to manage fetching WiZ data."""

    config_entry: WizConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: WizConfigEntry,
        bulb: wizlight,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=entry.title,
            update_interval=timedelta(seconds=15),
            # We don't want an immediate refresh since the device
            # takes a moment to reflect the state change
            request_refresh_debouncer=Debouncer(
                hass, _LOGGER, cooldown=REQUEST_REFRESH_DELAY, immediate=False
            ),
        )
        self._bulb = bulb

    @override
    async def _async_update_data(self) -> float | None:
        """Update the WiZ device."""
        ip_address = self._bulb.ip
        try:
            await self._bulb.updateState()
            if self._bulb.power_monitoring is not False:
                power: float | None = await self._bulb.get_power()
                async_clear_signing_issue(self.hass)
                return power
        except WIZ_EXCEPTIONS as ex:
            async_report_signing_error(self.hass, ex)
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"ip_address": ip_address},
            ) from ex
        async_clear_signing_issue(self.hass)
        return None
