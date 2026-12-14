"""Tests for what the ``trimlight_edge.show_pattern`` action takes, and what it sends."""

import json
from pathlib import Path

import pytest
import voluptuous as vol
import yaml
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv

from custom_components.trimlight_edge.const import (
    PATTERN_DEFAULT_PIXEL_LEN,
    PATTERN_DEFAULT_SPEED,
    PATTERN_MAX_BUILTIN_MODE,
    PATTERN_MAX_COLORS,
    PATTERN_MAX_COUNT,
    PATTERN_MAX_CUSTOM_MODE,
    PATTERN_MAX_PIXEL_LEN,
    SERVICE_SHOW_PATTERN,
)
from custom_components.trimlight_edge.pattern import SHOW_PATTERN_SCHEMA, build_pattern

_INTEGRATION = Path(__file__).parent.parent / "custom_components" / "trimlight_edge"

# The schema the way Home Assistant applies it to a call of the action.
_SCHEMA = cv.make_entity_service_schema(SHOW_PATTERN_SCHEMA)


def _fields(**data):
    """Return the action's fields as Home Assistant hands them to the light."""
    checked = _SCHEMA({"entity_id": "light.front_house", **data})
    del checked["entity_id"]
    return checked


def _pattern(current_brightness=255, **data):
    """Return what goes to the controller for a call with these fields."""
    return build_pattern(_fields(**data), current_brightness)


def _entry(index, count, color):
    return {"index": index, "count": count, "color": color, "disable": False}


# --------------------------------------------------------------------------- #
# The two calls the feature request gave as examples                          #
# --------------------------------------------------------------------------- #


def test_pattern_of_your_own_is_sent_as_a_custom_effect():
    """Colours and bulbs per colour, as API docs section 11 takes them."""
    assert _pattern(
        colors=["#FF0000", "#FFFFFF"],
        counts=[4, 4],
        mode=1,
        speed=60,
        brightness=200,
    ) == {
        "category": 1,
        "mode": 1,
        "speed": 60,
        "brightness": 200,
        "pixels": [_entry(0, 4, 0xFF0000), _entry(1, 4, 0xFFFFFF)],
    }


def test_built_in_animation_is_sent_as_a_built_in_effect():
    """An animation by its number, as API docs section 10 takes it."""
    assert _pattern(
        builtin=42, pixel_len=10, reverse=False, speed=100, brightness=200
    ) == {
        "category": 0,
        "mode": 42,
        "speed": 100,
        "brightness": 200,
        "pixelLen": 10,
        "reverse": False,
    }


# --------------------------------------------------------------------------- #
# Colours                                                                     #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("given", "sent"),
    [
        ("#FF0000", 0xFF0000),
        ("#00ff7f", 0x00FF7F),
        ("0000FF", 0x0000FF),
        ("  #FFC800 ", 0xFFC800),
        ([255, 0, 0], 0xFF0000),
        ([0, 128, 255], 0x0080FF),
        ((221, 100, 20), 0xDD6414),
        # A template renders its numbers as text.
        (["255", "255", "255"], 0xFFFFFF),
        ([0, 0, 0], 0x000000),
    ],
)
def test_colour_is_read_from_hex_or_from_red_green_and_blue(given, sent):
    assert _pattern(colors=[given])["pixels"] == [_entry(0, 1, sent)]


@pytest.mark.parametrize(
    "given",
    [
        # Hex digits left unquoted in YAML arrive as a number, and would
        # quietly turn into some other colour.
        112233,
        0xFF0000,
        "red",
        "#FFF",
        "#FF00000",
        "#GG0000",
        "0xFF0000",
        "",
        [255, 0],
        [255, 0, 0, 0],
        [256, 0, 0],
        [-1, 0, 0],
        ["x", 0, 0],
        None,
        True,
        1.5,
        {"red": 255},
    ],
)
def test_anything_else_is_refused_as_a_colour(given):
    with pytest.raises(vol.Invalid):
        _fields(colors=[given])


def test_refusal_of_a_colour_says_how_one_is_written():
    """The message is what an automation's trace, or the UI, shows."""
    with pytest.raises(vol.Invalid, match='"#RRGGBB" \\(in quotes\\)'):
        _fields(colors=[112233])
    with pytest.raises(vol.Invalid, match="'crimson' is not a colour"):
        _fields(colors=["crimson"])


def test_one_colour_need_not_be_in_a_list():
    assert _pattern(colors="#00FF00")["pixels"] == [_entry(0, 1, 0x00FF00)]


def test_red_green_and_blue_on_their_own_are_not_taken_for_one_colour():
    """``colors: [255, 0, 0]`` could as well be three colours, so it is refused."""
    with pytest.raises(vol.Invalid):
        _fields(colors=[255, 0, 0])


def test_only_the_colours_in_use_are_sent():
    """A short list, in order, and never more than the controller's 30 entries."""
    colours = [[index, 0, 255 - index] for index in range(PATTERN_MAX_COLORS)]
    pixels = _pattern(colors=colours, counts=[2] * PATTERN_MAX_COLORS)["pixels"]

    assert [entry["index"] for entry in pixels] == list(range(30))
    assert pixels[0] == _entry(0, 2, 0x0000FF)
    assert pixels[29] == _entry(29, 2, 0x1D00E2)

    with pytest.raises(vol.Invalid):
        _fields(colors=[*colours, "#FFFFFF"])
    with pytest.raises(vol.Invalid):
        _fields(colors=[])


# --------------------------------------------------------------------------- #
# Bulbs per colour                                                            #
# --------------------------------------------------------------------------- #


def test_every_colour_gets_one_bulb_when_no_counts_are_given():
    pixels = _pattern(colors=["#FF0000", "#00FF00", "#0000FF"])["pixels"]
    assert [entry["count"] for entry in pixels] == [1, 1, 1]


def test_counts_go_with_the_colours_in_order():
    pixels = _pattern(colors=["#FF0000", "#FFFFFF"], counts=[1, 60])["pixels"]
    assert pixels == [_entry(0, 1, 0xFF0000), _entry(1, 60, 0xFFFFFF)]


@pytest.mark.parametrize("counts", [[4], [4, 4, 4], []])
def test_counts_that_do_not_match_the_colours_are_refused(counts):
    """Padding or dropping a count would be a guess at the pattern meant."""
    with pytest.raises(ServiceValidationError, match="one count for each colour"):
        _pattern(colors=["#FF0000", "#FFFFFF"], counts=counts)


def test_refusal_of_mismatched_counts_says_how_many_of_each():
    with pytest.raises(ServiceValidationError) as raised:
        _pattern(colors=["#FF0000", "#FFFFFF"], counts=[4, 4, 4])
    assert str(raised.value) == (
        "Give one count for each colour: 'colors' lists 2, 'counts' lists 3"
    )


@pytest.mark.parametrize("count", [0, -1, PATTERN_MAX_COUNT + 1, "many", None])
def test_count_outside_what_the_controller_takes_is_refused(count):
    with pytest.raises(vol.Invalid):
        _fields(colors=["#FF0000"], counts=[count])


# --------------------------------------------------------------------------- #
# One kind of pattern per call                                                #
# --------------------------------------------------------------------------- #


def test_call_that_names_no_pattern_is_refused():
    with pytest.raises(ServiceValidationError) as raised:
        _pattern(speed=100, brightness=200)
    assert str(raised.value) == (
        "Give either 'colors', for a pattern of your own, or 'builtin', for"
        " one of the built-in animations"
    )


def test_call_that_names_both_kinds_is_refused():
    with pytest.raises(ServiceValidationError, match=r"not both$"):
        _pattern(colors=["#FF0000"], builtin=42)


@pytest.mark.parametrize(
    ("misplaced", "named"),
    [
        ({"counts": [4]}, "'counts'"),
        ({"mode": 1}, "'mode'"),
        ({"counts": [4], "mode": 1}, "'counts' and 'mode'"),
    ],
)
def test_fields_of_a_pattern_of_your_own_are_refused_with_a_built_in(
    misplaced, named
):
    """A ``mode`` next to ``builtin`` reads like the animation to play."""
    with pytest.raises(ServiceValidationError) as raised:
        _pattern(builtin=42, **misplaced)
    assert str(raised.value) == (
        f"{named} cannot be used with 'builtin': a built-in animation takes"
        " 'pixel_len' and 'reverse'"
    )


@pytest.mark.parametrize(
    ("misplaced", "named"),
    [
        ({"pixel_len": 10}, "'pixel_len'"),
        ({"reverse": False}, "'reverse'"),
        ({"pixel_len": 10, "reverse": True}, "'pixel_len' and 'reverse'"),
    ],
)
def test_fields_of_a_built_in_are_refused_with_a_pattern_of_your_own(
    misplaced, named
):
    with pytest.raises(ServiceValidationError) as raised:
        _pattern(colors=["#FF0000"], **misplaced)
    assert str(raised.value) == (
        f"{named} cannot be used with 'colors': a pattern of your own takes"
        " 'counts' and 'mode'"
    )


def test_field_the_action_does_not_have_is_refused():
    """A misspelt field fails the call. It is not quietly left out."""
    # Newer voluptuous suggests the field that was meant.
    refused = "extra keys not allowed|not a valid option"
    with pytest.raises(vol.Invalid, match=refused):
        _fields(colours=["#FF0000"])
    with pytest.raises(vol.Invalid, match=refused):
        _fields(builtin=42, effect="NEW YEAR")


# --------------------------------------------------------------------------- #
# What is left out, and the ranges                                            #
# --------------------------------------------------------------------------- #


def test_pattern_of_your_own_stands_still_at_medium_speed_by_default():
    pattern = _pattern(colors=["#FF0000"])
    assert (pattern["mode"], pattern["speed"]) == (0, PATTERN_DEFAULT_SPEED)


def test_built_in_animation_runs_forward_by_default():
    pattern = _pattern(builtin=0)
    assert pattern == {
        "category": 0,
        "mode": 0,
        "speed": PATTERN_DEFAULT_SPEED,
        "brightness": 255,
        "pixelLen": PATTERN_DEFAULT_PIXEL_LEN,
        "reverse": False,
    }


@pytest.mark.parametrize("kind", [{"colors": ["#FF0000"]}, {"builtin": 42}])
def test_pattern_keeps_the_brightness_the_light_has(kind):
    """Like a colour, a pattern named no brightness leaves it as it is."""
    assert _pattern(current_brightness=171, **kind)["brightness"] == 171
    assert _pattern(current_brightness=171, brightness=40, **kind)["brightness"] == 40


@pytest.mark.parametrize("kind", [{"colors": ["#FF0000"]}, {"builtin": 42}])
def test_light_dimmed_to_nothing_shows_its_pattern_at_full_brightness(kind):
    """A pattern at brightness 0 could not be seen at all."""
    assert _pattern(current_brightness=0, **kind)["brightness"] == 255


@pytest.mark.parametrize(
    ("kind", "field", "lowest", "highest"),
    [
        ({"colors": ["#FF0000"]}, "mode", 0, PATTERN_MAX_CUSTOM_MODE),
        ({"colors": ["#FF0000"]}, "speed", 0, 255),
        ({"colors": ["#FF0000"]}, "brightness", 1, 255),
        ({}, "builtin", 0, PATTERN_MAX_BUILTIN_MODE),
        ({"builtin": 42}, "pixel_len", 1, PATTERN_MAX_PIXEL_LEN),
        ({"builtin": 42}, "speed", 0, 255),
        ({"builtin": 42}, "brightness", 1, 255),
    ],
)
def test_number_is_taken_within_the_range_the_api_documents(
    kind, field, lowest, highest
):
    sent_as = {"builtin": "mode", "pixel_len": "pixelLen"}.get(field, field)
    for value in (lowest, highest):
        assert _pattern(**kind, **{field: value})[sent_as] == value
    for value in (lowest - 1, highest + 1, "fast", None):
        with pytest.raises(vol.Invalid):
            _fields(**kind, **{field: value})


def test_documented_ranges_are_the_ones_in_the_api_docs():
    """API docs sections 10 and 11: effect fields, and pixel fields."""
    assert PATTERN_MAX_COLORS == 30  # Pixel index range [0, 29].
    assert PATTERN_MAX_COUNT == 60  # Pixel count range [0, 60].
    assert PATTERN_MAX_CUSTOM_MODE == 16  # Custom effect modes [0, 16].
    assert PATTERN_MAX_BUILTIN_MODE == 179  # Built-in effect modes [0, 179].
    assert PATTERN_MAX_PIXEL_LEN == 90  # Pixel length range [1, 90].


def test_numbers_are_sent_as_whole_numbers_however_they_arrive():
    """The UI hands over a mode as text and a slider's value as a float."""
    pattern = _pattern(
        colors=["#FF0000"], counts=["4"], mode="3", speed=60.0, brightness="200"
    )
    assert pattern["mode"] == 3
    assert pattern["speed"] == 60
    assert pattern["brightness"] == 200
    assert pattern["pixels"] == [_entry(0, 4, 0xFF0000)]
    # What goes out is plain JSON, with no float where a whole number belongs.
    assert json.dumps(pattern) == json.dumps(
        {
            "category": 1,
            "mode": 3,
            "speed": 60,
            "brightness": 200,
            "pixels": [_entry(0, 4, 0xFF0000)],
        }
    )

    built_in = _pattern(builtin="42", pixel_len=30.0, reverse="true")
    assert (built_in["mode"], built_in["pixelLen"], built_in["reverse"]) == (
        42,
        30,
        True,
    )


# --------------------------------------------------------------------------- #
# What the UI is told about the action                                        #
# --------------------------------------------------------------------------- #


def _schema_fields() -> set[str]:
    return {str(marker) for marker in SHOW_PATTERN_SCHEMA}


def test_services_yaml_describes_the_fields_the_action_takes():
    """Each field shows up in the UI, and none the action would refuse."""
    services = yaml.safe_load((_INTEGRATION / "services.yaml").read_text())

    assert list(services) == [SERVICE_SHOW_PATTERN]
    action = services[SERVICE_SHOW_PATTERN]
    assert action["target"] == {
        "entity": {"integration": "trimlight_edge", "domain": "light"}
    }
    assert set(action["fields"]) == _schema_fields()
    # No field is required: which ones go together depends on the pattern.
    assert not any(field.get("required") for field in action["fields"].values())


def test_services_yaml_offers_the_ranges_the_action_takes():
    """A value picked in the UI is never one the action then refuses."""
    fields = yaml.safe_load((_INTEGRATION / "services.yaml").read_text())[
        SERVICE_SHOW_PATTERN
    ]["fields"]

    def limits(field):
        number = fields[field]["selector"]["number"]
        return number["min"], number["max"]

    assert limits("builtin") == (0, PATTERN_MAX_BUILTIN_MODE)
    assert limits("pixel_len") == (1, PATTERN_MAX_PIXEL_LEN)
    assert limits("speed") == (0, 255)
    assert limits("brightness") == (1, 255)
    assert fields["mode"]["selector"]["select"]["options"] == [
        str(mode) for mode in range(PATTERN_MAX_CUSTOM_MODE + 1)
    ]
    for field in ("builtin", "pixel_len", "speed", "brightness"):
        low, high = limits(field)
        kind = {} if field == "builtin" else {"builtin": 42}
        _fields(**kind, **{field: low})
        _fields(**kind, **{field: high})
    for mode in fields["mode"]["selector"]["select"]["options"]:
        _fields(colors=["#FF0000"], mode=mode)


@pytest.mark.parametrize("name", ["strings.json", "translations/en.json"])
def test_every_field_and_mode_has_its_text(name):
    """Home Assistant shows a field with no text under its bare key."""
    texts = json.loads((_INTEGRATION / name).read_text())
    action = texts["services"][SERVICE_SHOW_PATTERN]

    assert action["name"]
    assert action["description"]
    assert set(action["fields"]) == _schema_fields()
    for field in action["fields"].values():
        assert field["name"]
        assert field["description"]
    assert list(texts["selector"]["pattern_mode"]["options"]) == [
        str(mode) for mode in range(PATTERN_MAX_CUSTOM_MODE + 1)
    ]


def test_strings_and_their_english_translation_are_the_same():
    """A custom integration is shown its translations, not strings.json."""
    assert json.loads((_INTEGRATION / "strings.json").read_text()) == json.loads(
        (_INTEGRATION / "translations" / "en.json").read_text()
    )
