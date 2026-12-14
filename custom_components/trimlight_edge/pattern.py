"""What the ``trimlight_edge.show_pattern`` action takes, and what it sends.

The action plays a pattern on the strip straight from its inputs, through the
API's preview endpoint (API docs sections 10 and 11), so the pattern never
has to be saved on the controller. A pattern is either a custom one, a run of
colours with a number of bulbs for each that repeats along the strip, or one
of the controller's built-in animations.

Home Assistant checks each field against ``SHOW_PATTERN_SCHEMA`` before the
call reaches the light. ``build_pattern`` then checks that the fields
describe one pattern, and turns them into what the endpoint takes.
"""

from __future__ import annotations

import re
from typing import Any

import voluptuous as vol

from homeassistant.components.light import ATTR_BRIGHTNESS
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .const import (
    ATTR_BUILTIN,
    ATTR_COLORS,
    ATTR_COUNTS,
    ATTR_MODE,
    ATTR_PIXEL_LEN,
    ATTR_REVERSE,
    ATTR_SPEED,
    EFFECT_CATEGORY_BUILTIN,
    EFFECT_CATEGORY_CUSTOM,
    EFFECT_MODE_STATIC,
    PATTERN_DEFAULT_PIXEL_LEN,
    PATTERN_DEFAULT_SPEED,
    PATTERN_MAX_BUILTIN_MODE,
    PATTERN_MAX_COLORS,
    PATTERN_MAX_COUNT,
    PATTERN_MAX_CUSTOM_MODE,
    PATTERN_MAX_PIXEL_LEN,
)

_HEX_COLOR = re.compile(r"#?([0-9a-fA-F]{6})")


def _color(value: Any) -> int:
    """Validate one colour; return it as the decimal RGB integer the API takes.

    A colour is given as ``"#RRGGBB"`` or as ``[red, green, blue]``. A bare
    number is refused: hex digits left unquoted in YAML arrive as one
    (``112233``), and would quietly turn into some other colour.
    """
    if isinstance(value, str):
        match = _HEX_COLOR.fullmatch(value.strip())
        if match is None:
            raise vol.Invalid(f"'{value}' is not a colour like \"#FF0000\"")
        return int(match.group(1), 16)
    if isinstance(value, (list, tuple)) and len(value) == 3:
        red, green, blue = (cv.byte(part) for part in value)
        return (red << 16) | (green << 8) | blue
    raise vol.Invalid(
        'a colour is given as "#RRGGBB" (in quotes) or as [red, green, blue]'
    )


def _whole_number(minimum: int, maximum: int) -> vol.All:
    """Validate a whole number within the range the API documents."""
    return vol.All(vol.Coerce(int), vol.Range(min=minimum, max=maximum))


# One entry per field. Which fields go together is checked in build_pattern,
# where the message can say what to do about it.
SHOW_PATTERN_SCHEMA: dict[vol.Marker, Any] = {
    vol.Optional(ATTR_COLORS): vol.All(
        cv.ensure_list, vol.Length(min=1, max=PATTERN_MAX_COLORS), [_color]
    ),
    vol.Optional(ATTR_COUNTS): vol.All(
        cv.ensure_list, [_whole_number(1, PATTERN_MAX_COUNT)]
    ),
    vol.Optional(ATTR_MODE): _whole_number(0, PATTERN_MAX_CUSTOM_MODE),
    vol.Optional(ATTR_BUILTIN): _whole_number(0, PATTERN_MAX_BUILTIN_MODE),
    vol.Optional(ATTR_PIXEL_LEN): _whole_number(1, PATTERN_MAX_PIXEL_LEN),
    vol.Optional(ATTR_REVERSE): cv.boolean,
    vol.Optional(ATTR_SPEED): cv.byte,
    # From 1: at 0 the pattern would be one nobody can see, on a light that
    # Home Assistant shows as on.
    vol.Optional(ATTR_BRIGHTNESS): _whole_number(1, 255),
}


def _refuse_fields_of_the_other_kind(
    data: dict[str, Any], fields: tuple[str, ...], kind: str, given: str
) -> None:
    """Refuse fields that say nothing about the kind of pattern asked for.

    Sending the pattern without them would be a guess at what was meant: a
    ``mode`` next to ``builtin``, say, reads like the animation to play.
    """
    misplaced = [name for name in fields if name in data]
    if misplaced:
        names = " and ".join(f"'{name}'" for name in misplaced)
        raise ServiceValidationError(
            f"{names} cannot be used with '{given}': {kind}"
        )


def build_pattern(data: dict[str, Any], current_brightness: int) -> dict[str, Any]:
    """Return what the preview endpoint takes for the action's fields.

    ``current_brightness`` is the brightness the pattern gets when the action
    names none, so that a pattern, like a colour, leaves the brightness of
    the light as it is. A light dimmed to nothing is the exception: its
    pattern is shown at full brightness, since it could not be seen at all.

    Raises ServiceValidationError when the fields do not describe one
    pattern, before anything is sent to the controller.
    """
    colors: list[int] | None = data.get(ATTR_COLORS)
    builtin: int | None = data.get(ATTR_BUILTIN)
    if (colors is None) == (builtin is None):
        raise ServiceValidationError(
            f"Give either '{ATTR_COLORS}', for a pattern of your own, or"
            f" '{ATTR_BUILTIN}', for one of the built-in animations"
            + (", not both" if colors is not None else "")
        )
    speed: int = data.get(ATTR_SPEED, PATTERN_DEFAULT_SPEED)
    brightness: int = data.get(ATTR_BRIGHTNESS, current_brightness) or 255

    if builtin is not None:
        _refuse_fields_of_the_other_kind(
            data,
            (ATTR_COUNTS, ATTR_MODE),
            f"a built-in animation takes '{ATTR_PIXEL_LEN}' and '{ATTR_REVERSE}'",
            ATTR_BUILTIN,
        )
        return {
            "category": EFFECT_CATEGORY_BUILTIN,
            "mode": builtin,
            "speed": speed,
            "brightness": brightness,
            "pixelLen": data.get(ATTR_PIXEL_LEN, PATTERN_DEFAULT_PIXEL_LEN),
            "reverse": data.get(ATTR_REVERSE, False),
        }

    _refuse_fields_of_the_other_kind(
        data,
        (ATTR_PIXEL_LEN, ATTR_REVERSE),
        f"a pattern of your own takes '{ATTR_COUNTS}' and '{ATTR_MODE}'",
        ATTR_COLORS,
    )
    counts: list[int] | None = data.get(ATTR_COUNTS)
    if counts is None:
        counts = [1] * len(colors)
    elif len(counts) != len(colors):
        raise ServiceValidationError(
            f"Give one count for each colour: '{ATTR_COLORS}' lists"
            f" {len(colors)}, '{ATTR_COUNTS}' lists {len(counts)}"
        )
    return {
        "category": EFFECT_CATEGORY_CUSTOM,
        "mode": data.get(ATTR_MODE, EFFECT_MODE_STATIC),
        "speed": speed,
        "brightness": brightness,
        # Only the colours in use. The controller fills the list up to its
        # 30 entries itself, and showed short lists every time it was sent
        # one (measured with scripts/trimlight_preview_probe.py).
        "pixels": [
            {"index": index, "count": count, "color": color, "disable": False}
            for index, (color, count) in enumerate(zip(colors, counts, strict=True))
        ],
    }
