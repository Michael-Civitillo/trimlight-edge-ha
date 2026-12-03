"""Constants for the Trimlight Edge integration."""

DOMAIN = "trimlight"

CONF_CLIENT_ID = "client_id"
CONF_CLIENT_SECRET = "client_secret"

# How a config entry reaches its lights. Entries made before local control
# existed carry no such key and are cloud entries.
CONF_CONNECTION = "connection"
CONNECTION_CLOUD = "cloud"
CONNECTION_LOCAL = "local"
# A local entry's controller: its address, and the code it identifies itself
# with in discovery. The code is absent when the controller could not be asked
# for it, in which case the entry is known by its address alone.
CONF_HOST = "host"
CONF_DEVICE_CODE = "device_code"
CONF_NAME = "name"

# How many polls in a row a local controller may connect but stay silent
# before its light is shown as unavailable. A controller serves one app at a
# time, so it goes silent whenever the Trimlight app is open on a phone; the
# light keeps its last known state for that long instead of dropping out
# every time someone opens the app.
LOCAL_SILENT_POLLS_TOLERATED = 4

# ``TrimlightApiError.code`` values for a local controller that was reached
# and read, but cannot do what was asked. Negative so they can never be taken
# for one of the cloud's result codes.
LOCAL_ERROR_NO_SUCH_EFFECT = -1
LOCAL_ERROR_LIBRARY_FULL = -2

API_BASE_URL = "https://trimlight.ledhue.com/trimlight"

# Where users apply for the Client ID and Client Secret this integration
# needs, per Trimlight's support article "Does the Edge have an open API?".
# Kept out of strings.json: hassfest rejects URLs in translated strings and
# requires them to come in as a description placeholder.
API_CREDENTIALS_URL = f"{API_BASE_URL}/v1/api-credentials/apply"

UPDATE_INTERVAL = 30  # seconds

# Device switch states (from Trimlight V2 API docs section 5).
SWITCH_STATE_OFF = 0
SWITCH_STATE_MANUAL = 1
SWITCH_STATE_TIMER = 2

# Daily schedule repetition values (API docs appendix [6]).
SCHEDULE_REPETITION_TODAY = 0
SCHEDULE_REPETITION_EVERYDAY = 1
SCHEDULE_REPETITION_WEEKDAYS = 2
SCHEDULE_REPETITION_WEEKEND = 3

# The effect id a schedule entry carries when it runs the device's "combined
# effect", a rotation through up to five saved effects, rather than one saved
# effect (API docs section 16: "The combined effect id is fixed at 200"). The
# effects in the rotation are listed under ``combinedEffect.effectIds`` in the
# device detail.
COMBINED_EFFECT_ID = 200

# API minimum delay between requests (seconds).
# The Trimlight cloud server returns error 20000 on rapid requests.
API_REQUEST_MIN_INTERVAL = 0.3

# API result codes that mean the client credentials were rejected, rather
# than something transient. These raise the auth error so Home Assistant asks
# for the credentials again, instead of retrying a request that can never
# succeed. 10001 and 10002 are the clientId/signature and wrong-password codes
# from the API documentation; 12001 ("Invalid API authentication") was seen in
# the wild against a live account.
API_AUTH_ERROR_CODES = frozenset({10001, 10002, 12001})

# API result code the device detail call returns when the cloud can't parse
# what the controller has stored ("Device data could not be parsed. Please
# synchronize the device and retry"). It's data-dependent rather than
# transient — users have traced it to duplicate or oddly named saved effects,
# which only the Trimlight app can fix — so it's surfaced as a repair issue.
API_UNPARSEABLE_DEVICE_DATA_CODE = 12006

# Transient-error retry policy for cloud requests. The Trimlight cloud
# occasionally returns a 502/504 or drops a connection; a couple of quick
# retries ride those out instead of failing the whole update.
API_MAX_REQUEST_ATTEMPTS = 3
API_RETRY_BASE_BACKOFF = 0.5  # seconds; doubled on each retry

# Custom effect saved on the device for HA color picker control.
HA_COLOR_EFFECT_NAME = "HA Color"

# Effect categories (API docs sections 4.2 and 12, "Effect fields details"):
# 0 is a built-in effect, 1 a custom effect. The docs' request *examples*
# show 1/2 instead, which is where the 2 this integration used to send came
# from; the cloud now validates against the table and rejects anything else
# with error 12008 ("Valid values: 0 (built-in effect), 1 (custom effect)").
EFFECT_CATEGORY_BUILTIN = 0
EFFECT_CATEGORY_CUSTOM = 1

# Custom effect mode: STATIC (from API docs appendix [5]).
EFFECT_MODE_STATIC = 0
