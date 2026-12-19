"""What the pattern actions take, and what they send.

``trimlight_edge.show_pattern`` plays a pattern on the strip straight from its
inputs, through the API's preview endpoint (API docs sections 10 and 11), so
the pattern never has to be saved on the controller. A pattern is either a
custom one, a run of colours with a number of bulbs for each that repeats
along the strip, or one of the controller's built-in animations.

``trimlight_edge.save_pattern`` takes the same fields and a name, and saves the
pattern on the controller as one of its effects (API docs section 12).
``trimlight_edge.get_patterns`` goes the other way: it describes the effects a
controller has saved in those same fields.

Home Assistant checks each field against the action's schema before the call
reaches the light. ``build_pattern`` then checks that the fields describe one
pattern, and turns them into what the endpoints take.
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
    ATTR_LIGHTNING,
    ATTR_MODE,
    ATTR_NAME,
    ATTR_PIXEL_LEN,
    ATTR_REVERSE,
    ATTR_SNOW,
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
    PATTERN_NAME_MAX_LENGTH,
    PATTERN_SKIP,
)

_HEX_COLOR = re.compile(r"#?([0-9a-fA-F]{6})")

# What a name Home Assistant saves a pattern under is made of: the characters
# of the names controllers come with ("NEW YEAR", "VALENTINE'S DAY"), in
# either case, and digits. Saved effects with unusual characters in their
# names are one of the things users have traced API error 12006 to, after
# which Trimlight's cloud cannot read the controller at all and only the
# Trimlight app can put it right. So nothing else is let through.
_NAME_CHARACTERS = re.compile(r"[A-Za-z0-9 ']+")
# The apostrophes a phone's keyboard puts in for the plain one: the two
# curved quotation marks, the modifier letter, and the two accents.
_TYPED_APOSTROPHES = str.maketrans(
    dict.fromkeys("\u2018\u2019\u02bc\u0060\u00b4", "'")
)


def _color(value: Any) -> int | None:
    """Validate one colour; return it as the decimal RGB integer the API takes.

    A colour is given as ``"#RRGGBB"`` or as ``[red, green, blue]``. A bare
    number is refused: hex digits left unquoted in YAML arrive as one
    (``112233``), and would quietly turn into some other colour.

    ``"skip"`` in a colour's place stands for a section the pattern passes
    by, and comes back as None.
    """
    if isinstance(value, str):
        text = value.strip()
        if text.lower() == PATTERN_SKIP:
            return None
        match = _HEX_COLOR.fullmatch(text)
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


def tidy_name(name: str) -> str:
    """Return a name without the spaces around it, or runs of them inside it.

    A space at the end of an effect's name is another of the things error
    12006 has been traced to, and nobody can see one.
    """
    return " ".join(name.split())


def name_key(name: str) -> str:
    """Return what two effect names are compared by to tell if they clash.

    Names that differ only in upper and lower case, in their spacing, or in
    which apostrophe a keyboard put in, are taken for the same name. The
    Trimlight app lists names in capitals, where "Cars" and "CARS" could not
    be told apart, and two effects with one name are a cause of error 12006.
    """
    return tidy_name(name.translate(_TYPED_APOSTROPHES)).casefold()


def pattern_name(value: Any) -> str:
    """Validate a name Home Assistant gives a pattern; return it tidied up.

    Raises vol.Invalid for a name that does not keep to the rules. They are
    the rules for a name that is new to the controller. An effect that is
    already on it is saved over under the name it has (see
    ``TrimlightLight._name_to_save``).
    """
    name = tidy_name(cv.string(value).translate(_TYPED_APOSTROPHES))
    if not name:
        raise vol.Invalid("a pattern needs a name to be saved under")
    if len(name) > PATTERN_NAME_MAX_LENGTH:
        raise vol.Invalid(
            f"'{name}' is {len(name)} characters long; a pattern's name can"
            f" have up to {PATTERN_NAME_MAX_LENGTH}"
        )
    if _NAME_CHARACTERS.fullmatch(name) is None:
        raise vol.Invalid(
            f"'{name}' cannot be a pattern's name: use letters, digits,"
            " spaces and apostrophes only"
        )
    return name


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

# A pattern to save is described like one to show, and has a name. The name
# is checked by the light, which knows the names the controller already has.
SAVE_PATTERN_SCHEMA: dict[vol.Marker, Any] = {
    vol.Required(ATTR_NAME): cv.string,
    **SHOW_PATTERN_SCHEMA,
}

# The name of a saved effect to delete is taken as it is: it has to match one
# the controller has, and those were not all named by Home Assistant.
DELETE_PATTERN_SCHEMA: dict[vol.Marker, Any] = {
    vol.Required(ATTR_NAME): cv.string,
}

# The snow and lightning played over a saved effect, named the same way. One
# that is left out stays as the controller has it.
SET_OVERLAYS_SCHEMA: dict[vol.Marker, Any] = {
    vol.Required(ATTR_NAME): cv.string,
    vol.Optional(ATTR_SNOW): cv.boolean,
    vol.Optional(ATTR_LIGHTNING): cv.boolean,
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
    colors: list[int | None] | None = data.get(ATTR_COLORS)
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
    if all(color is None for color in colors):
        # Nothing but sections to pass by: a strip left dark, on a light
        # that Home Assistant shows as on.
        raise ServiceValidationError(
            f"'{ATTR_COLORS}' needs at least one colour next to the sections"
            f" to '{PATTERN_SKIP}'"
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
            {
                "index": index,
                "count": count,
                "color": color or 0,
                "disable": color is None,
            }
            for index, (color, count) in enumerate(zip(colors, counts, strict=True))
        ],
    }


def as_saved(pattern: dict[str, Any]) -> dict[str, Any]:
    """Return a pattern from ``build_pattern`` as the save endpoint is sent it.

    A custom pattern is saved with all 30 of its entries, the unused ones
    empty. That is the shape a controller reports its effects in, and the one
    every effect this integration has saved went out in (the colour picker's
    own, and each effect saved again for a new brightness). A short list was
    only ever measured on the preview endpoint.
    """
    pixels = pattern.get("pixels")
    if pixels is None:
        return dict(pattern)
    padding = [
        {"index": index, "count": 0, "color": 0, "disable": False}
        for index in range(len(pixels), PATTERN_MAX_COLORS)
    ]
    return {**pattern, "pixels": [*pixels, *padding]}


def _stored_number(effect: dict[str, Any], key: str, maximum: int) -> int | None:
    """Return a whole number a controller reports for an effect, if it is one."""
    value = effect.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= maximum else None


def describe_effect(effect: dict[str, Any], category: int | None) -> dict[str, Any]:
    """Return a saved effect in the fields ``save_pattern`` would take for it.

    The other way round from ``build_pattern``: what a controller reports for
    one of its effects, as the designer card needs it to show the effect and
    let it be changed. ``category`` is the kind of effect it is, as worked
    out from its shape.

    Only what the controller reports is passed on. A field it left out, or
    filled with something that is not a number in the field's range, is left
    out here too, and an effect that is neither a pattern of colours nor a
    built-in animation comes back with its name alone.

    A custom effect's entries that light nothing (a count of zero) say
    nothing about the pattern and are dropped, as ``build_pattern`` leaves
    them out. The number of bulbs is passed on as it is stored, even where it
    is more than ``save_pattern`` takes: the Trimlight app has let an entry
    hold up to 90.
    """
    described: dict[str, Any] = {ATTR_NAME: effect.get("name")}
    if category == EFFECT_CATEGORY_CUSTOM:
        colors: list[str] = []
        counts: list[int] = []
        pixels = effect.get("pixels")
        entries = (
            [entry for entry in pixels if isinstance(entry, dict)]
            if isinstance(pixels, list)
            else []
        )
        if all(
            _stored_number(entry, "index", PATTERN_MAX_COLORS) is not None
            for entry in entries
        ):
            # In the order the controller plays them. sorted() is stable, so
            # entries that share an index keep the order they came in.
            entries = sorted(entries, key=lambda entry: entry["index"])
        for entry in entries:
            count = entry.get("count")
            if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
                continue
            color = _stored_number(entry, "color", 0xFFFFFF)
            if entry.get("disable") is True:
                colors.append(PATTERN_SKIP)
            elif color is None:
                continue
            else:
                colors.append(f"#{color:06X}")
            counts.append(count)
        described[ATTR_COLORS] = colors
        described[ATTR_COUNTS] = counts
        mode = _stored_number(effect, "mode", PATTERN_MAX_CUSTOM_MODE)
        if mode is not None:
            described[ATTR_MODE] = mode
    elif category == EFFECT_CATEGORY_BUILTIN:
        builtin = _stored_number(effect, "mode", PATTERN_MAX_BUILTIN_MODE)
        if builtin is not None:
            described[ATTR_BUILTIN] = builtin
        pixel_len = _stored_number(effect, "pixelLen", PATTERN_MAX_PIXEL_LEN)
        if pixel_len:
            described[ATTR_PIXEL_LEN] = pixel_len
        if isinstance(effect.get("reverse"), bool):
            described[ATTR_REVERSE] = effect["reverse"]
    for key in (ATTR_SPEED, ATTR_BRIGHTNESS):
        value = _stored_number(effect, key, 255)
        if value is not None:
            described[key] = value
    return described
