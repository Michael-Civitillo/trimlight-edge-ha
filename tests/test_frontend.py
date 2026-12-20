"""Tests for the pattern designer card: how it is served, and what it holds.

The card is one JavaScript file with no build step, and nothing here runs it.
What these tests hold it to is the part that has to agree with the Python
side: the limits it checks a pattern against before it calls an action, the
names it shows for modes and animations, and the rules for a pattern's name.
A card that let through what an action refuses would only show the user the
action's error; one that held back what an action takes would be a limit
nobody could explain.
"""

import json
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.http import StaticPathConfig

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.trimlight import (
    CARD_FILE,
    CARD_URL,
    _async_serve_card,
    async_setup,
)
from custom_components.trimlight import pattern as pattern_module
from custom_components.trimlight.const import (
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    DOMAIN,
    PATTERN_DEFAULT_PIXEL_LEN,
    PATTERN_DEFAULT_SPEED,
    PATTERN_MAX_BUILTIN_MODE,
    PATTERN_MAX_COLORS,
    PATTERN_MAX_COUNT,
    PATTERN_MAX_CUSTOM_MODE,
    PATTERN_MAX_PIXEL_LEN,
    PATTERN_NAME_MAX_LENGTH,
    PATTERN_SKIP,
    SERVICE_CREATE_BACKUP,
    SERVICE_DELETE_PATTERN,
    SERVICE_GET_BACKUP,
    SERVICE_GET_PATTERNS,
    SERVICE_RESTORE_BACKUP,
    SERVICE_SAVE_PATTERN,
    SERVICE_SET_OVERLAYS,
    SERVICE_SHOW_PATTERN,
)

_REPO = Path(__file__).parent.parent
_CARD = CARD_FILE.read_text(encoding="utf-8")


def _number(name: str) -> int:
    """Return a whole number the card declares as ``const NAME = n;``."""
    found = re.search(rf"^const {name} = (\d+);$", _CARD, re.MULTILINE)
    assert found is not None, f"the card declares no number called {name}"
    return int(found.group(1))


def _list(name: str) -> list:
    """Return a list the card declares as ``const NAME = [ ... ];``."""
    found = re.search(rf"^const {name} = \[(.*?)\];$", _CARD, re.MULTILINE | re.DOTALL)
    assert found is not None, f"the card declares no list called {name}"
    # Written as JSON would have it, but for the comma after the last entry.
    return json.loads(f"[{found.group(1).strip().rstrip(',')}]")


# --------------------------------------------------------------------------- #
# How the card reaches the browser                                            #
# --------------------------------------------------------------------------- #


def _with_a_frontend(hass) -> AsyncMock:
    """Make ``hass`` look like one that runs its frontend; return what serves."""
    hass.config.components.update({"http", "frontend"})
    hass.http = MagicMock()
    hass.http.async_register_static_paths = AsyncMock()
    return hass.http.async_register_static_paths


async def test_card_is_served_and_the_frontend_is_told_to_load_it(hass):
    """Nobody has to set up a dashboard resource for the card."""
    serve = _with_a_frontend(hass)
    with patch("custom_components.trimlight.add_extra_js_url") as load:
        assert await async_setup(hass, {})

    serve.assert_awaited_once_with(
        [StaticPathConfig(CARD_URL, str(CARD_FILE), cache_headers=True)]
    )
    load.assert_called_once()
    assert load.call_args.args[0] is hass
    url = load.call_args.args[1]
    assert re.fullmatch(re.escape(CARD_URL) + r"\?v=[0-9a-f]{12}", url)


async def test_card_address_changes_with_the_file(hass, tmp_path):
    """A browser keeps the file for a month, so an update needs a new address."""
    _with_a_frontend(hass)
    urls = []
    for content in ("one", "two", "one"):
        changed = tmp_path / "card.js"
        changed.write_text(content)
        with (
            patch("custom_components.trimlight.CARD_FILE", changed),
            patch("custom_components.trimlight.add_extra_js_url") as load,
        ):
            await _async_serve_card(hass)
        urls.append(load.call_args.args[1])

    assert urls[0] != urls[1]
    assert urls[0] == urls[2]


def test_card_address_carries_the_integrations_own_name():
    """So that this version and one under another domain can both serve theirs."""
    assert CARD_URL == f"/{DOMAIN}/trimlight-pattern-designer.js"
    assert CARD_FILE.is_file()
    assert CARD_FILE.parent.parent.name == DOMAIN


@pytest.mark.parametrize("running", [set(), {"http"}, {"frontend"}])
async def test_home_assistant_without_a_frontend_is_set_up_all_the_same(
    hass, running
):
    """The card is an extra: without a frontend to load it, nothing is served."""
    hass.config.components.update(running)
    hass.http = MagicMock()
    hass.http.async_register_static_paths = AsyncMock()
    with patch("custom_components.trimlight.add_extra_js_url") as load:
        assert await async_setup(hass, {})

    hass.http.async_register_static_paths.assert_not_awaited()
    load.assert_not_called()


async def test_card_that_cannot_be_read_does_not_stop_the_lights(hass, tmp_path, caplog):
    """A file lost from the installation costs the card, not the integration."""
    serve = _with_a_frontend(hass)
    with (
        patch("custom_components.trimlight.CARD_FILE", tmp_path / "gone.js"),
        patch("custom_components.trimlight.add_extra_js_url") as load,
    ):
        assert await async_setup(hass, {})

    serve.assert_not_awaited()
    load.assert_not_called()
    assert "pattern designer card could not be read" in caplog.text


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_card_is_served_once_however_many_accounts_are_set_up(hass):
    """It belongs to the integration, not to an entry."""
    serve = _with_a_frontend(hass)
    with (
        patch("custom_components.trimlight.add_extra_js_url") as load,
        patch("custom_components.trimlight.TrimlightApi", return_value=MagicMock()),
        patch(
            "custom_components.trimlight.async_get_clientsession",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.trimlight.coordinator.TrimlightCoordinator"
            "._async_update_data",
            return_value={},
        ),
    ):
        for client_id in ("first", "second"):
            entry = MockConfigEntry(
                domain=DOMAIN,
                data={CONF_CLIENT_ID: client_id, CONF_CLIENT_SECRET: "secret"},
                unique_id=client_id,
            )
            entry.add_to_hass(hass)
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
        # Taken down and set up again, as a reload does.
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    serve.assert_awaited_once()
    load.assert_called_once()


def test_manifest_has_the_frontend_set_up_first_without_requiring_it():
    """``after_dependencies``: used when it is there, not pulled in when not."""
    manifest = json.loads((CARD_FILE.parent.parent / "manifest.json").read_text())
    assert manifest["after_dependencies"] == ["frontend", "http"]
    assert "frontend" not in manifest["dependencies"]


# --------------------------------------------------------------------------- #
# What the card holds in common with the integration                          #
# --------------------------------------------------------------------------- #


def test_card_is_plain_ascii():
    """So that it reads the same whatever encoding a browser takes it for."""
    assert _CARD.isascii()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MAX_COLORS", PATTERN_MAX_COLORS),
        ("MAX_COUNT", PATTERN_MAX_COUNT),
        ("MAX_PIXEL_LEN", PATTERN_MAX_PIXEL_LEN),
        ("DEFAULT_SPEED", PATTERN_DEFAULT_SPEED),
        ("DEFAULT_PIXEL_LEN", PATTERN_DEFAULT_PIXEL_LEN),
        ("NAME_MAX_LENGTH", PATTERN_NAME_MAX_LENGTH),
    ],
)
def test_card_checks_a_pattern_against_the_limits_the_actions_have(name, value):
    assert _number(name) == value


def test_card_calls_the_actions_by_their_names():
    """It also finds the integration by them, whatever its domain is."""
    assert sorted(_list("ACTIONS")) == sorted(
        [
            SERVICE_SHOW_PATTERN,
            SERVICE_SAVE_PATTERN,
            SERVICE_DELETE_PATTERN,
            SERVICE_GET_PATTERNS,
            SERVICE_SET_OVERLAYS,
            SERVICE_GET_BACKUP,
            SERVICE_CREATE_BACKUP,
            SERVICE_RESTORE_BACKUP,
        ]
    )
    # The two that answer with data are asked for their answer.
    assert sorted(_list("ANSWERING")) == sorted([SERVICE_GET_PATTERNS, SERVICE_GET_BACKUP])
    services = (CARD_FILE.parent.parent / "services.yaml").read_text(encoding="utf-8")
    for action in _list("ACTIONS"):
        assert re.search(rf"^{action}:$", services, re.MULTILINE), action
    # The domain is found, never written down: under another one the card
    # would otherwise call actions that are not there. A pattern code starts
    # with the key "trimlight", the code's own mark, which is left out here.
    assert not re.search(rf"""["'`]{DOMAIN}["'`](?!:)""", _CARD)
    assert not re.search(r"""domain: ["'`](?!light["'`])""", _CARD)


def test_card_marks_a_skipped_section_the_way_the_actions_read_it():
    assert re.search(r'^const SKIP = "(.*)";$', _CARD, re.MULTILINE).group(1) == (
        PATTERN_SKIP
    )


def test_card_names_the_modes_as_the_action_does():
    """In the order of their numbers, which is what the action is sent."""
    strings = json.loads((CARD_FILE.parent.parent / "strings.json").read_text())
    options = strings["selector"]["pattern_mode"]["options"]
    modes = _list("MODES")

    assert len(modes) == PATTERN_MAX_CUSTOM_MODE + 1
    assert [f"{name} ({number})" for number, name in enumerate(modes)] == [
        options[str(number)] for number in range(len(modes))
    ]


def test_card_names_the_built_in_animations_as_the_readme_does():
    """One list of the 180, in two places, has to stay one list."""
    listed: dict[int, str] = {}
    for line in (_REPO / "README.md").read_text(encoding="utf-8").splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        for number, name in zip(cells[0::2], cells[1::2], strict=False):
            if line.startswith("| ") and number.isdigit():
                listed[int(number)] = name
    builtins = _list("BUILTINS")

    assert len(builtins) == PATTERN_MAX_BUILTIN_MODE + 1
    assert builtins == [listed[number] for number in range(len(builtins))]


def test_card_holds_a_name_to_the_rules_the_light_does():
    """The characters a new name may have, and the apostrophes taken for one."""
    characters = re.search(r"^const NAME_CHARACTERS = /\^(.*)\$/;$", _CARD, re.MULTILINE)
    assert characters.group(1) == pattern_module._NAME_CHARACTERS.pattern

    typed = re.search(r"^const TYPED_APOSTROPHES = /\[(.*)\]/g;$", _CARD, re.MULTILINE)
    as_text = typed.group(1).encode("ascii").decode("unicode_escape")
    assert {ord(character) for character in as_text} == set(
        pattern_module._TYPED_APOSTROPHES
    )


def test_card_reads_what_get_patterns_answers_with():
    """Every key of the answer the card relies on is one the light gives."""
    light = (CARD_FILE.parent.parent / "light.py").read_text(encoding="utf-8")
    answer = light[light.index("async def async_get_patterns") :]
    answer = answer[: answer.index("async def _async_turn_on")]
    for key in (
        "patterns", "count", "max_patterns", "reserved_names", "problem",
        "overlays_problem", "on_timer",
    ):
        assert f'"{key}"' in answer, key
        assert f"raw.{key}" in _CARD, key
    for key in ("in_use", "colors", "counts", "mode", "builtin", "pixel_len", "reverse"):
        assert f"raw.{key}" in _CARD, key
    # Snow and lightning, by the names the set_overlays action takes.
    assert "ATTR_SNOW" in answer
    assert "ATTR_LIGHTNING" in answer
    assert "raw.snow" in _CARD
    assert "raw.lightning" in _CARD


def test_card_reads_what_get_backup_answers_with():
    light = (CARD_FILE.parent.parent / "light.py").read_text(encoding="utf-8")
    answer = light[light.index("async def async_get_backup") :]
    answer = answer[: answer.index("async def _async_turn_on")]
    for key in ("backed_up", "time", "label"):
        assert f'"{key}"' in answer, key
        assert f"raw.{key}" in _CARD, key


def test_card_shares_patterns_through_this_repository():
    """The gallery it reads and the form it fills in are this repository's."""
    manifest = json.loads((CARD_FILE.parent.parent / "manifest.json").read_text())
    repository = re.search(r'^const REPOSITORY = "(.*)";$', _CARD, re.MULTILINE).group(1)
    assert manifest["documentation"].lower().startswith(
        f"https://github.com/{repository}".lower()
    )
    template = re.search(r'^const SHARE_TEMPLATE = "(.*)";$', _CARD, re.MULTILINE).group(1)
    form = (_REPO / ".github" / "ISSUE_TEMPLATE" / template).read_text(encoding="utf-8")
    # The field the card fills in, by the id GitHub fills it in by.
    assert re.search(r"^\s+id: code$", form, re.MULTILINE)
    assert (_REPO / "patterns" / "index.json").is_file()
    assert "/main/patterns/index.json`" in _CARD
