"""Tests for the pattern gallery: scripts/gallery.py, its files, and its issue form.

The script runs on a bare GitHub runner, so it has its own copy of the limits
save_pattern holds a pattern to, and of the names the card gives the modes.
These tests hold the copies to the originals, and the gallery's files to the
script that makes them.
"""

import importlib.util
import json
import random
import re
import unicodedata
from pathlib import Path

import pytest
import yaml

from custom_components.trimlight_edge import CARD_FILE
from custom_components.trimlight_edge import pattern as pattern_module
from custom_components.trimlight_edge.const import (
    HA_COLOR_EFFECT_NAME,
    PATTERN_DEFAULT_SPEED,
    PATTERN_MAX_COLORS,
    PATTERN_MAX_COUNT,
    PATTERN_MAX_CUSTOM_MODE,
    PATTERN_NAME_MAX_LENGTH,
    PATTERN_SKIP,
)

_REPO = Path(__file__).parent.parent
_CARD = CARD_FILE.read_text(encoding="utf-8")

_spec = importlib.util.spec_from_file_location("gallery", _REPO / "scripts" / "gallery.py")
gallery = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gallery)


def _card_list(name):
    found = re.search(rf"^const {name} = \[(.*?)\];$", _CARD, re.MULTILINE | re.DOTALL)
    return json.loads(f"[{found.group(1).strip().rstrip(',')}]")


def _card_value(name):
    return re.search(rf"^const {name} = (.*);$", _CARD, re.MULTILINE).group(1)


# --------------------------------------------------------------------------- #
# What the script holds in common with the integration and the card             #
# --------------------------------------------------------------------------- #


def test_script_holds_a_pattern_to_what_save_pattern_takes():
    assert gallery.MAX_COLORS == PATTERN_MAX_COLORS
    assert gallery.MAX_COUNT == PATTERN_MAX_COUNT
    assert gallery.MAX_MODE == PATTERN_MAX_CUSTOM_MODE
    assert gallery.DEFAULT_SPEED == PATTERN_DEFAULT_SPEED
    assert gallery.NAME_MAX_LENGTH == PATTERN_NAME_MAX_LENGTH
    assert gallery.SKIP == PATTERN_SKIP
    assert gallery.NAME_CHARACTERS.pattern == pattern_module._NAME_CHARACTERS.pattern
    assert {ord(char) for char in gallery.TYPED_APOSTROPHES} == set(
        pattern_module._TYPED_APOSTROPHES
    )
    assert gallery.RESERVED_NAMES == (HA_COLOR_EFFECT_NAME,)


def test_script_and_card_agree():
    """On the modes' names, the share code's form, and where the gallery is."""
    assert list(gallery.MODES) == _card_list("MODES")
    assert int(_card_value("SHARE_VERSION")) == gallery.SHARE_VERSION
    assert _card_value("REPOSITORY") == f'"{gallery.REPOSITORY}"'
    assert int(_card_value("MAX_CODE_LENGTH")) == gallery.MAX_CODE_LENGTH
    assert int(_card_value("GALLERY_TEXT")) == gallery.MAX_DESCRIPTION


def test_issue_form_asks_for_what_the_script_reads():
    form = yaml.safe_load(
        (_REPO / ".github" / "ISSUE_TEMPLATE" / "share_pattern.yml").read_text(encoding="utf-8")
    )
    fields = {item["id"]: item for item in form["body"] if "id" in item}

    # The card fills the code in by its id.
    assert fields["code"]["attributes"]["label"] == gallery.FIELD_CODE
    assert fields["description"]["attributes"]["label"] == gallery.FIELD_DESCRIPTION
    assert fields["occasion"]["attributes"]["label"] == gallery.FIELD_OCCASION
    assert fields["occasion"]["attributes"]["options"] == list(gallery.OCCASIONS)
    assert fields["sharing"]["attributes"]["label"] == gallery.FIELD_SHARING
    assert "pattern" in form["labels"]
    # Without a render, GitHub writes the code into the issue as it was typed.
    assert "render" not in fields["code"]["attributes"]
    # The workflow knows a shared pattern by the code's heading.
    workflow = (_REPO / ".github" / "workflows" / "gallery.yml").read_text(encoding="utf-8")
    assert f"'### {gallery.FIELD_CODE}'" in workflow
    assert gallery.MARKER in workflow


# --------------------------------------------------------------------------- #
# The gallery's files                                                           #
# --------------------------------------------------------------------------- #


def test_gallery_files_are_up_to_date():
    """The index, the previews and the page are what the patterns' files make."""
    assert gallery.check() == []


def test_every_pattern_in_the_gallery_is_one_the_card_can_save():
    entries = gallery.load_entries()
    assert entries
    for entry in entries:
        pattern = entry["pattern"]
        assert gallery.name_problem(entry["name"]) is None
        assert all(1 <= count <= PATTERN_MAX_COUNT for count in pattern["counts"])
        assert any(color != PATTERN_SKIP for color in pattern["colors"])
        # The code the page gives is one the card reads back to the same pattern.
        code = json.loads(gallery.share_code(entry))
        assert gallery.read_pattern(code) == pattern


def test_index_is_what_the_card_reads():
    index = json.loads((_REPO / "patterns" / "index.json").read_text(encoding="utf-8"))
    assert index["version"] == gallery.INDEX_VERSION
    for entry in index["patterns"]:
        assert set(entry) == {"id", "name", "author", "occasion", "description", "pattern"}
    for key in ("pattern", "name", "author", "description", "occasion"):
        assert f"raw.{key}" in _CARD, key


def test_preview_holds_nothing_but_colors_and_numbers():
    svg = gallery.preview_file(
        {"colors": ["#FF0000", "skip", "#000000"], "counts": [2, 1, 3], "mode": 0, "speed": 127}
    )
    # Short patterns are drawn bulb by bulb, repeated to 24 at least.
    assert svg.count("<circle") == 24
    assert re.fullmatch(r'[\s\w<>/="#:.\-]+', svg)
    long = gallery.preview_file({"colors": ["#FF0000", "#00FF00"], "counts": [60, 60]})
    assert long.count("<circle") == 0
    assert long.count('<rect x=') == 2


# --------------------------------------------------------------------------- #
# Reading a shared pattern                                                      #
# --------------------------------------------------------------------------- #

_CODE = (
    '{"trimlight":1,"name":"CANDY CANE","colors":["#ff0000","#FFFFFF"],'
    '"counts":[4,4],"mode":1,"speed":90,"snow":true}'
)


def _issue_body(code=_CODE, *, occasion="Christmas", description="Stripes.", ticked=True):
    """An issue as GitHub writes one from the form."""
    return (
        f"### Pattern code\n\n{code}\n\n"
        f"### Occasion\n\n{occasion}\n\n"
        f"### Description\n\n{description}\n\n"
        f"### Sharing\n\n- [{'X' if ticked else ' '}] I made this pattern, and anyone may use it."
    )


def test_pattern_shared_through_the_form_is_read_as_the_card_wrote_it():
    entry = gallery.entry_from_issue(_issue_body(), 42, "someone", [])

    assert entry == {
        "id": "candy-cane",
        "name": "CANDY CANE",
        "author": "someone",
        "occasion": "Christmas",
        "description": "Stripes.",
        "issue": 42,
        "pattern": {
            "colors": ["#FF0000", "#FFFFFF"],
            "counts": [4, 4],
            "mode": 1,
            "speed": 90,
            "snow": True,
        },
    }


@pytest.mark.parametrize(
    "code",
    [
        f"```json\n{_CODE}\n```",
        _CODE.replace('"', "\u201c", 1),
        f"Here it is: {_CODE} thanks!",
    ],
)
def test_code_is_read_however_it_was_pasted(code):
    entry = gallery.entry_from_issue(_issue_body(code), 1, "someone", [])
    assert entry["name"] == "CANDY CANE"


def test_issue_with_its_lines_ended_in_crlf_is_read_the_same():
    """An issue edited somewhere that ends its lines in \\r\\n reads as the form wrote it."""
    body = _issue_body()
    for ends in ("\r\n", "\r"):
        assert gallery.entry_from_issue(
            body.replace("\n", ends), 42, "someone", []
        ) == gallery.entry_from_issue(body, 42, "someone", [])


def test_left_out_answers_are_not_taken_for_text():
    entry = gallery.entry_from_issue(
        _issue_body(description="_No response_", occasion="Something else"), 1, "someone", []
    )
    assert entry["description"] == ""
    assert entry["occasion"] == "Other"


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"colors": ["#FF0000", "red"]}, "The color of dot 2 is not a color"),
        ({"counts": [4, 61]}, "Dot 2 does not have from 1 to 60 bulbs"),
        ({"counts": [4, True]}, "Dot 2 does not have from 1 to 60 bulbs"),
        ({"colors": ["skip", "skip"]}, "skipped sections alone"),
        ({"colors": ["#FF0000"] * 31, "counts": [1] * 31}, "the most is 30"),
        ({"counts": [4]}, "a different number of colors"),
        ({"mode": 17}, "not one of the 17"),
        ({"speed": 256}, "not from 0 to 255"),
        ({"snow": "yes"}, "'snow' is neither true nor false"),
        ({"name": "A NAME FAR TOO LONG"}, "longer than 16"),
        ({"name": "@someone"}, "letters, digits, spaces and apostrophes only"),
        ({"name": "ha color"}, "keeps for its color picker"),
        ({"name": ""}, "has no name"),
        ({"builtin": 3}, "not the controller's built-in animations"),
        ({"trimlight": 2}, "form this gallery does not know"),
    ],
)
def test_pattern_save_pattern_would_refuse_is_refused(change, problem):
    raw = {**json.loads(_CODE), **change}
    with pytest.raises(gallery.Refused) as refused:
        gallery.entry_from_issue(_issue_body(json.dumps(raw)), 1, "someone", [])
    assert problem in " ".join(refused.value.problems)


@pytest.mark.parametrize(
    "code", ["", "no code here", '{"trimlight":1,', "[1, 2]", "{" + " " * 5000 + "}"]
)
def test_issue_without_a_code_is_refused(code):
    with pytest.raises(gallery.Refused):
        gallery.entry_from_issue(_issue_body(code), 1, "someone", [])


def test_pattern_needs_the_box_ticked():
    with pytest.raises(gallery.Refused, match="Tick the box"):
        gallery.entry_from_issue(_issue_body(ticked=False), 1, "someone", [])


def test_problems_do_not_quote_what_was_sent():
    """A comment on GitHub that quoted an @name would notify somebody."""
    raw = {**json.loads(_CODE), "colors": ["@someone", "#FFFFFF"], "name": "@someone"}
    with pytest.raises(gallery.Refused) as refused:
        gallery.entry_from_issue(_issue_body(json.dumps(raw)), 1, "someone", [])

    comment = gallery.comment_refused(refused.value)
    assert "@" not in comment
    assert comment.startswith(gallery.MARKER)


def test_description_is_one_line_of_plain_text():
    entry = gallery.entry_from_issue(
        _issue_body(description="Look **here** [x](https://e.vil) <b>\u202e"),
        1, "someone", [],
    )
    assert entry["description"] == "Look **here** [x](https://e.vil) <b>"
    shown = gallery.markdown_text(entry["description"])
    assert shown == r"Look \*\*here\*\* \[x\](https\://e.vil) &lt;b&gt;"
    cut = gallery.clean_text("word " * 100, gallery.MAX_DESCRIPTION)
    assert len(cut) == 200
    assert cut.endswith("wo...")


# Long descriptions that are cut where a space was, so the cut text is shorter
# than the limit. The first is how the review found it.
_CUT_ON_A_SPACE = [
    "a" * 198 + " more words follow here",
    "a" * 196 + " " + "more words " * 5,
]
_CUT_IDS = ["as-found", "several-words"]


@pytest.mark.parametrize("description", _CUT_ON_A_SPACE, ids=_CUT_IDS)
def test_cut_description_comes_back_unchanged_from_a_second_cleaning(description):
    once = gallery.clean_text(description, gallery.MAX_DESCRIPTION)
    assert len(once) <= gallery.MAX_DESCRIPTION
    assert once.endswith("...")
    assert gallery.clean_text(once, gallery.MAX_DESCRIPTION) == once


def test_any_description_comes_back_unchanged_from_a_second_cleaning():
    """read_entry cleans what a file holds again, and refuses it if it changes."""
    pieces = [
        "a", "word", "longerword", " ", "  ", "\t", "\n", ".", "\u2026",
        "\u00a0", "\ufb01", "e\u0301", "\u200b", "\u202e", "\U0001f384", "_No response_",
    ]
    rng = random.Random(2026)
    for _ in range(3000):
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(0, 160)))
        once = gallery.clean_text(text, gallery.MAX_DESCRIPTION)
        assert len(once) <= gallery.MAX_DESCRIPTION, text
        assert gallery.clean_text(once, gallery.MAX_DESCRIPTION) == once, text


def test_new_pattern_gets_a_file_name_no_other_has():
    entries = [{"id": "candy-cane"}, {"id": "candy-cane-2"}]
    assert gallery.new_id("CANDY CANE", entries) == "candy-cane-3"
    assert gallery.new_id("VALENTINE'S", entries) == "valentines"
    # Not the name of the gallery's index.
    assert gallery.new_id("INDEX", entries) == "index-2"


def test_gallery_file_named_like_the_index_is_refused():
    with pytest.raises(gallery.Refused, match="gallery's own files"):
        gallery.read_entry({}, "index")


# --------------------------------------------------------------------------- #
# The workflow's two steps                                                      #
# --------------------------------------------------------------------------- #


@pytest.fixture
def folder(tmp_path):
    """A gallery of its own, with one pattern in it."""
    (tmp_path / "patterns").mkdir()
    folder = tmp_path / "patterns"
    entry = gallery.read_entry(
        json.loads((_REPO / "patterns" / "candy-cane.json").read_text(encoding="utf-8")),
        "candy-cane",
    )
    (folder / "candy-cane.json").write_text(gallery.entry_file(entry), encoding="utf-8")
    gallery.build(folder)
    return folder


@pytest.fixture
def issue(monkeypatch):
    def share(body=None, number=7, author="someone", author_id="1234"):
        monkeypatch.setenv("ISSUE_BODY", body if body is not None else _issue_body())
        monkeypatch.setenv("ISSUE_NUMBER", str(number))
        monkeypatch.setenv("ISSUE_AUTHOR", author)
        monkeypatch.setenv("ISSUE_AUTHOR_ID", author_id)

    return share


def test_check_issue_says_whether_the_pattern_can_go_in(folder, issue, tmp_path):
    comment = tmp_path / "comment.md"
    issue()
    assert gallery.check_issue(comment, folder) == 0
    assert "is ready for the gallery" in comment.read_text(encoding="utf-8")

    issue(_issue_body(ticked=False))
    gallery.check_issue(comment, folder)
    assert "can't go into the gallery yet" in comment.read_text(encoding="utf-8")


def test_add_issue_adds_the_pattern_and_makes_the_rest(folder, issue, tmp_path):
    comment, message = tmp_path / "comment.md", tmp_path / "message.txt"
    issue()

    assert gallery.add_issue(comment, message, folder) == gallery.ADDED

    # Its name is taken, so it gets a file name of its own.
    added = json.loads((folder / "candy-cane-2.json").read_text(encoding="utf-8"))
    assert added["author"] == "someone"
    assert added["issue"] == 7
    assert (folder / "previews" / "candy-cane-2.svg").is_file()
    assert gallery.check(folder) == []
    index = json.loads((folder / "index.json").read_text(encoding="utf-8"))
    assert [entry["id"] for entry in index["patterns"]] == ["candy-cane", "candy-cane-2"]
    assert "is in the [pattern gallery]" in comment.read_text(encoding="utf-8")
    assert message.read_text(encoding="utf-8") == (
        "gallery: add CANDY CANE\n\nShared in #7 by someone.\n\n"
        "Co-authored-by: someone <1234+someone@users.noreply.github.com>\n"
    )

    # Labelled again, it is not added twice.
    assert gallery.add_issue(comment, message, folder) == gallery.PRESENT
    assert len(list(folder.glob("*.json"))) == 3  # Two patterns and the index.
    # And a check after it was added says where it is.
    gallery.check_issue(comment, folder)
    assert "is in the [pattern gallery]" in comment.read_text(encoding="utf-8")


def test_pattern_named_like_the_index_is_added_under_a_name_of_its_own(
    folder, issue, tmp_path
):
    comment, message = tmp_path / "comment.md", tmp_path / "message.txt"
    issue(_issue_body(_CODE.replace("CANDY CANE", "INDEX")))

    gallery.check_issue(comment, folder)
    assert "is ready for the gallery" in comment.read_text(encoding="utf-8")
    assert gallery.add_issue(comment, message, folder) == gallery.ADDED
    assert json.loads((folder / "index-2.json").read_text(encoding="utf-8"))["name"] == "INDEX"
    index = json.loads((folder / "index.json").read_text(encoding="utf-8"))
    assert [entry["id"] for entry in index["patterns"]] == ["candy-cane", "index-2"]
    assert gallery.check(folder) == []


def test_add_issue_refuses_a_pattern_that_cannot_go_in(folder, issue, tmp_path):
    comment, message = tmp_path / "comment.md", tmp_path / "message.txt"
    issue(_issue_body("no code"))

    assert gallery.add_issue(comment, message, folder) == gallery.REFUSED
    assert not message.exists()
    assert gallery.check(folder) == []
    assert len(list(folder.glob("*.json"))) == 2


@pytest.mark.parametrize("description", _CUT_ON_A_SPACE, ids=_CUT_IDS)
def test_pattern_with_a_long_description_said_to_be_ready_is_added(
    folder, issue, tmp_path, description
):
    comment, message = tmp_path / "comment.md", tmp_path / "message.txt"
    issue(_issue_body(description=description))

    gallery.check_issue(comment, folder)
    assert "is ready for the gallery" in comment.read_text(encoding="utf-8")
    assert gallery.add_issue(comment, message, folder) == gallery.ADDED
    assert gallery.check(folder) == []
    added = json.loads((folder / "candy-cane-2.json").read_text(encoding="utf-8"))
    assert added["description"].endswith("...")


def test_check_issue_reads_the_pattern_back_as_the_gallery_would(
    folder, issue, tmp_path, monkeypatch
):
    """A pattern the gallery could not read back is refused by the check.

    Not after the label is added, when all the workflow can say is that
    something went wrong. Shown with the cut that used to end in an
    ellipsis character, which a second cleaning changed.
    """

    def cut_with_an_ellipsis(value, limit):
        text = " ".join(unicodedata.normalize("NFKC", value).split())
        return text[: limit - 1].rstrip() + "\u2026" if len(text) > limit else text

    monkeypatch.setattr(gallery, "clean_text", cut_with_an_ellipsis)
    comment = tmp_path / "comment.md"
    issue(_issue_body(description=_CUT_ON_A_SPACE[0]))

    gallery.check_issue(comment, folder)
    said = comment.read_text(encoding="utf-8")
    assert "can't go into the gallery yet" in said
    assert "'description'" in said


def test_broken_gallery_file_is_found(folder):
    (folder / "broken.json").write_text('{"name": "BROKEN"}', encoding="utf-8")
    with pytest.raises(gallery.Refused):
        gallery.load_entries(folder)
    assert gallery.main(["check"]) == 0  # The repository's own gallery is fine.


def test_page_and_preview_out_of_date_are_found(folder):
    (folder / "README.md").write_text("changed by hand\n", encoding="utf-8")
    (folder / "previews" / "gone.svg").write_text("<svg/>", encoding="utf-8")

    problems = gallery.check(folder)

    assert any("README.md is out of date" in problem for problem in problems)
    assert any("gone.svg is the preview of no pattern" in problem for problem in problems)
    gallery.build(folder)
    assert gallery.check(folder) == []


def test_code_that_was_cut_off_is_said_to_be():
    with pytest.raises(gallery.Refused, match="not complete"):
        gallery.entry_from_issue(_issue_body('{"trimlight":1,"colors":["#FF0000"]'), 1, "a", [])
