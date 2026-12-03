"""Constants for the GoAccess integration."""

from __future__ import annotations

DOMAIN = "goaccess"

SUPABASE_URL = "https://nhzvvrsfmtnsyabdhjsd.supabase.co"
SUPABASE_PUBLISHABLE_KEY = "sb_publishable_6JYzkVG1mL71hJ03Yo6GJw_CnO0KK53"
BACKEND_URL = "https://backend-356131498600.us-west2.run.app"
APP_ORIGIN = "https://app.goaccesscontrol.com"
IMAGE_PROXY_ORIGIN = "https://proxy.goaccesscontrol.com"

CONF_EMAIL = "email"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_USER_ID = "user_id"
CONF_COMMUNITY_ID = "community_id"
CONF_HOUSEHOLDS = "households"
CONF_SCAN_INTERVAL = "scan_interval"
CONF_ENABLE_ACCESS_LOGS = "enable_access_logs"
CONF_ENABLE_COMMUNITY_DATA = "enable_community_data"

DEFAULT_SCAN_INTERVAL = 60
MIN_SCAN_INTERVAL = 15
MAX_SCAN_INTERVAL = 3600

DEFAULT_ENABLE_ACCESS_LOGS = True
DEFAULT_ENABLE_COMMUNITY_DATA = True

EVENT_ACCESS_LOG = "goaccess_access_event"

ACCESS_EVENT_TYPES: list[str] = [
    "visitor_entry",
    "resident_entry",
    "amenity_access",
    "access_denied",
    "access_event",
]

REQUEST_TIMEOUT_SECONDS = 25
ACCESS_LOG_PAGE_LIMIT = 25
