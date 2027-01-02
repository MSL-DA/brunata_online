"""Addresses, request headers and fixed values for the Brunata API."""

BASE_URL = "https://online.brunata.com"
API_URL = f"{BASE_URL}/online-webservice/v2/rest"

# Sent as Referer on API calls. Brunata's readings page, not the meters
# endpoint, which is built in async_get_meters().
REFERER_URL = f"{BASE_URL}/react-online/meters-values"

ISSUE_TRACKER_URL = "https://github.com/MSL-DA/brunata_online/issues"

# The only meter types that become entities; anything else, including a missing
# or unreadable meterType, is skipped.
#
#   1 = heat cost allocator (radiator)
#   2 = water
#   5 = electricity
#   6 = energy (heat meter, issue #93)
#
# Smoke and leak detectors (12 and 13) are left out on purpose: polling is
# hourly, so an entity for them would invite automations that react up to an
# hour late. Add a type only after reading its number in Brunata's meterType
# table, never by inference from a unit.
SUPPORTED_METER_TYPES = frozenset({1, 2, 5, 6})

# Index 0 of Brunata's measurementUnit table: no unit stated.
UNDEFINED_UNIT = "undefined"

# Brunata sits behind bot protection, so requests look like the web app's.
# Updated by hand; no test can tell when the version is outdated. If logins
# start failing without explanation, check here first. Chromium derives the
# "Not A Brand" entry and the order of Sec-Ch-Ua from the major version
# (components/embedder_support/user_agent_utils.cc), so they move with it.
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36 Edg/159.0.0.0"
    ),
    "Sec-Ch-Ua": (
        '"Microsoft Edge";v="159", "Not/A)Brand";v="8", "Chromium";v="159"'
    ),
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
    "Accept-Language": "en",
}

# Language of the lookup tables that turn meterType and unit codes into names.
LOCALE = "en"

OIDC_BASE_URL = f"{BASE_URL}/iam/realms/online-prod/protocol/openid-connect"
AUTHORIZE_URL = f"{OIDC_BASE_URL}/auth"
TOKEN_URL = f"{OIDC_BASE_URL}/token"

# The portal's public OAuth client. There is no secret; PKCE stands in for one.
CLIENT_ID = "82770188-c92e-4d16-927d-a15c472eda55"
REDIRECT_URI = f"{BASE_URL}/auth-redirect"

# offline_access makes Keycloak issue a refresh token, so a renewal is one POST
# instead of a full login.
AUTH_SCOPE = "openid offline_access"

REQUEST_TIMEOUT = 15.0
