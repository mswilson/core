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
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.helpers import device_registry as dr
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
        if self._async_abort_if_in_home(mac):
            return self.async_abort(reason="already_configured")
        await self._async_connect_discovered_or_abort()
        return await self.async_step_discovery_confirm()

    def _async_abort_if_in_home(self, mac: str) -> bool:
        """Return True if this bulb is owned by an imported home.

        The home hub entry owns its bulbs, so a discovered bulb that belongs to
        one must not prompt a separate card. If the bulb isn't set up yet (e.g.
        it was offline when the home was set up), reload the home so it picks
        the bulb up now that it is reachable.
        """
        local = self._async_local_integration()
        norm = normalize_mac(mac)
        if norm not in local.devices:
            return False
        home_entry = next(
            (
                entry
                for entry in self._async_current_entries(include_ignore=False)
                if entry.data.get(CONF_LOCAL_INTEGRATION)
                and entry.data.get(CONF_HOME_ID) == local.data.get("home_id")
            ),
            None,
        )
        if home_entry is None:
            return False
        device = dr.async_get(self.hass).async_get_device_by_connection(
            (dr.CONNECTION_NETWORK_MAC, norm), home_entry.entry_id
        )
        if device is None:
            self.hass.config_entries.async_schedule_reload(home_entry.entry_id)
        return True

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
        """Import the WiZ app's "Local integrations" export link.

        Creates a single home hub entry carrying the udp_signing_key + the
        names/rooms/groups; its setup owns every imported bulb by MAC.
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
        in-memory key/metadata the home entry's setup reads.
        """
        store = self.hass.data.setdefault(DOMAIN, {})
        local = store.get(DATA_LOCAL_INTEGRATION)
        if local is None:
            local = store[DATA_LOCAL_INTEGRATION] = LocalIntegration(self.hass)
        return local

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
        """Refresh the home export by re-pasting a new link.

        Reloading the home entry re-resolves and sets up any changed bulbs.
        """
        reconfigure_entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                data = await self._async_local_integration().async_import_url(
                    user_input[CONF_URL]
                )
            except LocalIntegrationError:
                errors["base"] = "cannot_fetch"
            else:
                await self.async_set_unique_id(f"home_{data.get('home_id')}")
                self._abort_if_unique_id_mismatch()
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
