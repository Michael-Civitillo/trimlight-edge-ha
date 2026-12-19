"""Constants for the Trimlight Edge integration."""

DOMAIN = "trimlight_edge"

# The domain this integration had up to 1.6.0. Home Assistant 2026.12 ships
# an integration of its own under that name (for the Edge Pro, over the local
# network), so this one gave it up in 2.0.0. Entries, devices and entities the
# 1.x versions left under it are taken over; see ``takeover.py``.
LEGACY_DOMAIN = "trimlight"
# What every 1.x manifest was called. It tells this integration's old folder
# from anything else that might sit at ``custom_components/trimlight``.
LEGACY_NAME = "Trimlight Edge"

CONF_CLIENT_ID = "client_id"
CONF_CLIENT_SECRET = "client_secret"

# A config entry's default title; the placeholder takes the Client ID, masked.
# Home Assistant prints entry titles in its own log lines ("Config entry '...'
# for trimlight_edge integration not ready yet"), and those get pasted into bug
# reports like any other.
ENTRY_TITLE = "Trimlight ({})"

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

# The ``trimlight_edge.show_pattern`` action and its fields. The brightness field
# is the light platform's own ``brightness``.
SERVICE_SHOW_PATTERN = "show_pattern"
# The actions the pattern designer card is built on. ``save_pattern`` takes
# what ``show_pattern`` takes, and a name to save it under.
SERVICE_SAVE_PATTERN = "save_pattern"
SERVICE_DELETE_PATTERN = "delete_pattern"
SERVICE_GET_PATTERNS = "get_patterns"
# Snow and lightning played over a saved effect, and the backup of a
# controller that Trimlight's cloud keeps.
SERVICE_SET_OVERLAYS = "set_overlays"
SERVICE_CREATE_BACKUP = "create_backup"
SERVICE_RESTORE_BACKUP = "restore_backup"
SERVICE_GET_BACKUP = "get_backup"
ATTR_NAME = "name"
ATTR_SNOW = "snow"
ATTR_LIGHTNING = "lightning"
ATTR_COLORS = "colors"
ATTR_COUNTS = "counts"
ATTR_MODE = "mode"
ATTR_SPEED = "speed"
ATTR_BUILTIN = "builtin"
ATTR_PIXEL_LEN = "pixel_len"
ATTR_REVERSE = "reverse"

# What the effect/preview endpoint takes (API docs sections 10 and 11,
# "Effect fields details" and "Pixel fields details"). A custom effect has up
# to 30 pixel entries (index range [0, 29]) of up to 60 bulbs each and a mode
# in [0, 16]; a built-in effect has a mode in [0, 179] and a pixel length in
# [1, 90].
PATTERN_MAX_COLORS = 30
PATTERN_MAX_COUNT = 60
PATTERN_MAX_CUSTOM_MODE = 16
PATTERN_MAX_BUILTIN_MODE = 179
PATTERN_MAX_PIXEL_LEN = 90
# What a pattern gets when the action leaves these out: the speed the colour
# slot is saved with, and the pixel length of the API docs' own example.
PATTERN_DEFAULT_SPEED = 127
PATTERN_DEFAULT_PIXEL_LEN = 10
# What stands in a pattern's ``colors`` for a section the pattern passes by:
# that many bulbs stay off whatever the pattern does. It is the dot with the
# "X" in the Trimlight app, which Trimlight's user guide calls zoning ("will
# allow all diodes in that sequence address to be permanently shut off during
# the use of this pattern"), and the ``disable`` flag of a pixel entry in the
# API ("Custom pixel disable").
PATTERN_SKIP = "skip"

# How many effects a controller keeps (API docs section 12: "Up to 60 effects
# can be saved").
PATTERN_MAX_SAVED = 60

# What a controller can play over a saved effect, by the ``overlayType`` the
# API gives it (API docs section 4.10, "Overlay effect fields details").
OVERLAY_LIGHTNING = 0
OVERLAY_SNOW = 1
# The longest name Home Assistant saves a pattern under. Nothing documents
# what a controller takes. A name it cut short would come back in its list as
# a different one, and saving the pattern again would then leave two effects
# with the same name, which is one of the things that stops Trimlight's cloud
# reading a controller at all (API error 12006). So this is the length of the
# longest effect name this integration has been built and tested against,
# "INDEPENDENCE DAY", and no longer. Raise it once a longer name has been
# seen to come back whole from a controller.
PATTERN_NAME_MAX_LENGTH = 16
