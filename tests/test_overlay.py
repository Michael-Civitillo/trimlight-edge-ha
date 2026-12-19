"""Tests for the snow and lightning list helpers."""

import pytest

from custom_components.trimlight_edge.overlay import (
    overlays_on,
    read_overlays,
    with_overlays,
)

SNOW, LIGHTNING = 1, 0


def _entries(*pairs):
    return [{"overlayType": kind, "targetEffect": target} for kind, target in pairs]


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"overlayEffects": _entries((SNOW, 2), (LIGHTNING, 5))}, [(SNOW, 2), (LIGHTNING, 5)]),
        ({"overlayEffects": []}, []),
        # The API takes null for "no overlays".
        ({"overlayEffects": None}, []),
        # Not reported at all: older than version 1.4.0 of the API.
        ({}, None),
        ({"overlayEffects": "snow"}, None),
        # One entry that cannot be read back exactly spoils the whole list:
        # sent back without it, the list would take that overlay away.
        ({"overlayEffects": [*_entries((SNOW, 2)), "lightning"]}, None),
        ({"overlayEffects": [{"overlayType": True, "targetEffect": 2}]}, None),
        ({"overlayEffects": [{"overlayType": 1, "targetEffect": "2"}]}, None),
        ({"overlayEffects": [{"overlayType": 1}]}, None),
    ],
)
def test_read_overlays(data, expected):
    assert read_overlays(data) == expected


def test_overlays_on_says_what_plays_over_one_effect():
    overlays = [(SNOW, 2), (LIGHTNING, 5), (LIGHTNING, 2)]
    assert overlays_on(overlays, 2) == (True, True)
    assert overlays_on(overlays, 5) == (False, True)
    assert overlays_on(overlays, 9) == (False, False)


def test_with_overlays_keeps_every_other_effect_as_it_was():
    overlays = [(LIGHTNING, 5), (SNOW, 7)]
    assert with_overlays(overlays, 2, True, False) == _entries(
        (LIGHTNING, 5), (SNOW, 7), (SNOW, 2)
    )


def test_with_overlays_takes_away_only_what_is_to_go():
    overlays = [(SNOW, 2), (LIGHTNING, 5), (LIGHTNING, 2)]
    assert with_overlays(overlays, 2, True, False) == _entries((SNOW, 2), (LIGHTNING, 5))
    assert with_overlays(overlays, 2, False, False) == _entries((LIGHTNING, 5))


def test_with_overlays_adds_snow_then_lightning():
    assert with_overlays([], 3, True, True) == _entries((SNOW, 3), (LIGHTNING, 3))


def test_with_overlays_sends_back_what_it_does_not_know():
    """An entry listed twice, or of a kind the API may add later, goes back as it was."""
    overlays = [(SNOW, 2), (SNOW, 2), (7, 2)]
    assert with_overlays(overlays, 2, True, True) == _entries(
        (SNOW, 2), (SNOW, 2), (7, 2), (LIGHTNING, 2)
    )
