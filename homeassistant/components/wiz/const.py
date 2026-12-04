"""Constants for the WiZ Platform integration."""

from datetime import timedelta

from pywizlight.bulb import PIR_SOURCE
from pywizlight.exceptions import (
    WizLightConnectionError,
    WizLightNotKnownBulb,
    WizLightTimeOutError,
)

DOMAIN = "wiz"
DEFAULT_NAME = "WiZ"

DISCOVER_SCAN_TIMEOUT = 10
DISCOVERY_INTERVAL = timedelta(minutes=15)

WIZ_EXCEPTIONS = (
    OSError,
    WizLightTimeOutError,
    TimeoutError,
    WizLightConnectionError,
    ConnectionRefusedError,
)
WIZ_CONNECT_EXCEPTIONS = (WizLightNotKnownBulb, *WIZ_EXCEPTIONS)

SIGNAL_WIZ_PIR = "wiz_pir_{}"
OCCUPANCY_SOURCES = frozenset({PIR_SOURCE, "wfsens"})

# Local-integration (home JSON export) ingest.
# A "home" config entry (created by pasting the WiZ app's "Local integrations"
# link) carries this flag; per-bulb entries do not. The parsed export
# (udp_signing_key + per-MAC names/rooms/groups) is kept in an HA Store and
# consumed by each bulb entry, matched by MAC.
CONF_LOCAL_INTEGRATION = "local_integration"
CONF_HOME_ID = "home_id"
DATA_LOCAL_INTEGRATION = "local_integration"
STORAGE_KEY = f"{DOMAIN}_local_integration"
STORAGE_VERSION = 1

# When a home only allows verified (signed) local control, firmware rejects
# commands we cannot sign: -32602 for an unsigned request, -32605 for a bad
# signature. These are detected to raise a repair guiding the user.
SIGNING_ERROR_CODES = (-32602, -32605)
ISSUE_SIGNING_REQUIRED = "signing_required"
