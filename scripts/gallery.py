#!/usr/bin/env python3
"""The pattern gallery: patterns made in the pattern designer card, and shared.

Each pattern in the gallery is one file, ``patterns/<id>.json``. From those,
``build`` makes what is read and shown:

* ``patterns/index.json``, the list the pattern designer card reads from GitHub;
* ``patterns/previews/<id>.svg``, a picture of each pattern along a strip;
* ``patterns/README.md``, the gallery's page on GitHub.

Patterns come in through the "Share a pattern" issue form, which the card fills
in. The gallery workflow (``.github/workflows/gallery.yml``) runs
``check-issue`` on each one, which says in a comment whether it can go in, and
``add-issue`` once a maintainer labels it ``add-to-gallery``, which adds it and
builds the rest.

    python scripts/gallery.py build
    python scripts/gallery.py check
    python scripts/gallery.py check-issue --comment FILE
    python scripts/gallery.py add-issue --comment FILE --message FILE

The issue comes from the environment: ISSUE_BODY, ISSUE_NUMBER, ISSUE_AUTHOR
and ISSUE_AUTHOR_ID. What it says is data: it is read, checked, and written
out as text, never run.

The standard library only, so that it runs on a bare runner. The limits are
those of the integration's save_pattern action, and tests/test_gallery.py
holds them, and the names of the modes, to the integration's and the card's.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
GALLERY = ROOT / "patterns"

REPOSITORY = "Michael-Civitillo/trimlight-edge-ha"
PAGE_URL = f"https://github.com/{REPOSITORY}/blob/main/patterns/README.md"

# What save_pattern takes (const.py and pattern.py of the integration).
MAX_COLORS = 30
MAX_COUNT = 60
MAX_MODE = 16
MAX_SPEED = 255
DEFAULT_SPEED = 127
NAME_MAX_LENGTH = 16
NAME_CHARACTERS = re.compile(r"[A-Za-z0-9 ']+")
TYPED_APOSTROPHES = "\u2018\u2019\u02bc\u0060\u00b4"
SKIP = "skip"
RESERVED_NAMES = ("HA Color",)
# File names the gallery's own files have: patterns/index.json is its index.
RESERVED_IDS = frozenset({"index"})

# The form of a share code, and of the index, as the card reads them.
SHARE_VERSION = 1
INDEX_VERSION = 1
MAX_CODE_LENGTH = 4000
MAX_DESCRIPTION = 200
MAX_PROBLEMS = 8

# The first line of the workflow's comment on an issue, by which it finds it.
MARKER = "<!-- trimlight-gallery -->"

# How a pattern of colors moves, by its number: the card's MODES.
MODES = (
    "Static", "Chase forward", "Chase backward", "Chase middle to out",
    "Chase out to middle", "Stars", "Breath", "Comet forward", "Comet backward",
    "Comet middle to out", "Comet out to middle", "Wave forward",
    "Wave backward", "Wave middle to out", "Wave out to middle", "Strobe",
    "Solid fade",
)

# The occasions the form offers, in the order the gallery's page has them.
OCCASIONS = (
    "Christmas", "Winter", "New Year", "Lunar New Year", "Valentine's Day",
    "St. Patrick's Day", "Easter", "Pride", "Canada Day", "Independence Day",
    "Halloween", "Diwali", "Thanksgiving", "Hanukkah", "Sports", "Birthday",
    "Everyday", "Other",
)

# The labels of the issue form's fields, as GitHub writes them into the issue.
FIELD_CODE = "Pattern code"
FIELD_DESCRIPTION = "Description"
FIELD_OCCASION = "Occasion"
FIELD_SHARING = "Sharing"

_HEX = re.compile(r"#[0-9A-Fa-f]{6}")
_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
_HEADING = re.compile(r"^###[ \t]+(.+?)[ \t]*$", re.MULTILINE)
_TICKED = re.compile(r"^\s*-\s*\[[xX]\]", re.MULTILINE)
# Markup that works anywhere in a line, and at its start. The colon is
# escaped so that no address turns into a link.
_MARKUP = re.compile(r"([\\`*_\[\]~|:])")
_LEADING = re.compile(r"^([#+=-]|\d+(?=[.)]))")
_QUOTES = "\u201c\u201d\u201e\u201f\u2033"


class Refused(ValueError):
    """A pattern that cannot go into the gallery, with what keeps it out."""

    def __init__(self, problems: list[str]) -> None:
        # Each said once, and not so many that the point is lost.
        problems = list(dict.fromkeys(problems))
        if len(problems) > MAX_PROBLEMS:
            problems = [*problems[: MAX_PROBLEMS - 1], "And more besides."]
        super().__init__(" ".join(problems))
        self.problems = problems


# --------------------------------------------------------------------------- #
# Reading a pattern                                                             #
# --------------------------------------------------------------------------- #


def _whole(value: Any) -> bool:
    """Return True for an int, which a JSON boolean is not."""
    return isinstance(value, int) and not isinstance(value, bool)


def tidy_name(value: str) -> str:
    """Return a name the way save_pattern reads it: plain apostrophes, single spaces."""
    for apostrophe in TYPED_APOSTROPHES:
        value = value.replace(apostrophe, "'")
    return " ".join(value.split())


def name_problem(name: str) -> str | None:
    """Return why save_pattern would not take a name for a new pattern, if it would not.

    What the problems say never quotes what was sent: they go into a comment
    on GitHub, where an @name would notify somebody.
    """
    if not name:
        return "The pattern has no name. Name it in the card, then copy its code again."
    if len(name) > NAME_MAX_LENGTH:
        return f"The name is longer than {NAME_MAX_LENGTH} characters."
    if not NAME_CHARACTERS.fullmatch(name):
        return "A name can have letters, digits, spaces and apostrophes only."
    if name.casefold() in {reserved.casefold() for reserved in RESERVED_NAMES}:
        return "That name is the one Home Assistant keeps for its color picker."
    return None


def read_pattern(raw: Any) -> dict[str, Any]:
    """Return a pattern of colors as the gallery keeps it, from a code or an entry.

    Held to what save_pattern takes. The keys come in the order the card's
    share code has them. Raises Refused with everything that keeps it out.
    """
    if not isinstance(raw, dict):
        raise Refused(["That is not a pattern code."])
    if raw.get("trimlight", SHARE_VERSION) != SHARE_VERSION:
        raise Refused(["The code is of a form this gallery does not know."])
    if "builtin" in raw:
        raise Refused(
            ["The gallery takes patterns of colors, not the controller's built-in animations."]
        )
    colors, counts = raw.get("colors"), raw.get("counts")
    if not isinstance(colors, list) or not isinstance(counts, list) or not colors:
        raise Refused(["The code has no colors and bulbs in it."])
    problems: list[str] = []
    if len(colors) != len(counts):
        problems.append("The code has a different number of colors and of bulb counts.")
    if len(colors) > MAX_COLORS:
        problems.append(f"The pattern has {len(colors)} dots, and the most is {MAX_COLORS}.")
    read_colors: list[str] = []
    for dot, color in enumerate(colors, start=1):
        if color == SKIP:
            read_colors.append(SKIP)
        elif isinstance(color, str) and _HEX.fullmatch(color):
            read_colors.append(color.upper())
        else:
            problems.append(f"The color of dot {dot} is not a color like #FF0000.")
    if read_colors and all(color == SKIP for color in read_colors):
        problems.append("The pattern is skipped sections alone, with no color in it.")
    for dot, count in enumerate(counts, start=1):
        if not _whole(count) or not 1 <= count <= MAX_COUNT:
            problems.append(f"Dot {dot} does not have from 1 to {MAX_COUNT} bulbs.")
    mode = raw.get("mode", 0)
    if not _whole(mode) or not 0 <= mode <= MAX_MODE:
        problems.append(f"The animation is not one of the {MAX_MODE + 1} the card offers.")
    speed = raw.get("speed", DEFAULT_SPEED)
    if not _whole(speed) or not 0 <= speed <= MAX_SPEED:
        problems.append(f"The speed is not from 0 to {MAX_SPEED}.")
    for key in ("snow", "lightning"):
        if key in raw and not isinstance(raw[key], bool):
            problems.append(f"'{key}' is neither true nor false.")
    if problems:
        raise Refused(problems)
    pattern: dict[str, Any] = {
        "colors": read_colors,
        "counts": list(counts),
        "mode": mode,
        "speed": speed,
    }
    for key in ("snow", "lightning"):
        if raw.get(key) is True:
            pattern[key] = True
    return pattern


def read_code(text: str) -> dict[str, Any]:
    """Return what a share code holds, as it was pasted: in a code block, or with curled quotes.

    Raises Refused when there is no code to read.
    """
    body = text.strip()
    for quote in _QUOTES:
        body = body.replace(quote, '"')
    start, end = body.find("{"), body.rfind("}")
    if start < 0:
        raise Refused(
            ["There is no pattern code in the issue. Copy it from the card: Share, then Copy code."]
        )
    if end - start >= MAX_CODE_LENGTH:
        raise Refused(["That is too long to be a pattern code."])
    try:
        raw = json.loads(body[start : end + 1]) if end > start else None
    except json.JSONDecodeError:
        raw = None
    if raw is None:
        raise Refused(["The pattern code is not complete. Copy all of it, from { to }."])
    if not isinstance(raw, dict):
        raise Refused(["That is not a pattern code."])
    return raw


def share_code(entry: dict[str, Any]) -> str:
    """Return an entry's share code, written the way the card writes one."""
    return json.dumps(
        {"trimlight": SHARE_VERSION, "name": entry["name"], **entry["pattern"]},
        separators=(",", ":"),
    )


def clean_text(value: str, limit: int) -> str:
    """Return text on one line, without control or formatting characters, cut to ``limit``.

    What it returns comes back unchanged from a second cleaning, which is how
    read_entry checks a pattern's file. So a text that is cut ends in three
    full stops: the ellipsis character would come back from NFKC as three
    full stops, and longer than ``limit``.
    """
    text = unicodedata.normalize("NFKC", value)
    text = "".join(" " if unicodedata.category(char)[0] == "C" else char for char in text)
    text = " ".join(text.split())
    if text == "_No response_":
        return ""
    if len(text) > limit:
        text = text[: limit - 3].rstrip() + "..."
    return text


# --------------------------------------------------------------------------- #
# The gallery's files                                                           #
# --------------------------------------------------------------------------- #


def read_entry(raw: Any, entry_id: str) -> dict[str, Any]:
    """Return a pattern of the gallery as its file has it, checked. Raises Refused."""
    where = f"patterns/{entry_id}.json"
    if not _ID.fullmatch(entry_id):
        raise Refused([f"{where}: the file's name has to be lower-case letters, digits and dashes."])
    if entry_id in RESERVED_IDS:
        raise Refused([f"{where}: that is the name of one of the gallery's own files."])
    if not isinstance(raw, dict):
        raise Refused([f"{where}: not a pattern."])
    problems: list[str] = []
    name = raw.get("name")
    problem = name_problem(name) if isinstance(name, str) else "The pattern has no name."
    if problem or name != tidy_name(name):
        problems.append(f"{where}: {problem or 'the name is not written tidily.'}")
    author = raw.get("author")
    if not isinstance(author, str) or not _LOGIN.fullmatch(author):
        problems.append(f"{where}: 'author' has to be a GitHub username.")
    if raw.get("occasion") not in OCCASIONS:
        problems.append(f"{where}: 'occasion' has to be one of {', '.join(OCCASIONS)}.")
    description = raw.get("description", "")
    if not isinstance(description, str) or description != clean_text(description, MAX_DESCRIPTION):
        problems.append(f"{where}: 'description' has to be one line of up to {MAX_DESCRIPTION} characters.")
    issue = raw.get("issue")
    if issue is not None and (not _whole(issue) or issue < 1):
        problems.append(f"{where}: 'issue' has to be the number of the issue it was shared in.")
    try:
        pattern = read_pattern(raw.get("pattern"))
    except Refused as refused:
        problems.extend(f"{where}: {problem}" for problem in refused.problems)
    else:
        if pattern != raw["pattern"]:
            problems.append(f"{where}: the pattern is not written the way the gallery keeps it.")
    unknown = set(raw) - {"name", "author", "occasion", "description", "issue", "pattern"}
    if unknown:
        problems.append(f"{where}: {', '.join(sorted(unknown))} is not part of a pattern's file.")
    if problems:
        raise Refused(problems)
    entry: dict[str, Any] = {
        "id": entry_id,
        "name": name,
        "author": author,
        "occasion": raw["occasion"],
        "description": description,
    }
    if issue is not None:
        entry["issue"] = issue
    entry["pattern"] = pattern
    return entry


def entry_file(entry: dict[str, Any]) -> str:
    """Return the file a pattern of the gallery is kept in."""
    kept = {key: value for key, value in entry.items() if key != "id"}
    return json.dumps(kept, indent=2, ensure_ascii=False) + "\n"


def _order(entry: dict[str, Any]) -> tuple[int, str, str]:
    return (OCCASIONS.index(entry["occasion"]), entry["name"].casefold(), entry["id"])


def load_entries(folder: Path = GALLERY) -> list[dict[str, Any]]:
    """Return the patterns of the gallery, checked, in the order its page has them."""
    entries: list[dict[str, Any]] = []
    problems: list[str] = []
    for path in sorted(folder.glob("*.json")):
        if path.name == "index.json":
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            entries.append(read_entry(raw, path.stem))
        except json.JSONDecodeError as err:
            problems.append(f"patterns/{path.name}: not JSON ({err}).")
        except Refused as refused:
            problems.extend(refused.problems)
    if problems:
        raise Refused(problems)
    return sorted(entries, key=_order)


def index_file(entries: list[dict[str, Any]]) -> str:
    """Return the gallery's index, which the card reads."""
    index = {
        "version": INDEX_VERSION,
        "patterns": [
            {key: value for key, value in entry.items() if key != "issue"}
            for entry in entries
        ],
    }
    return json.dumps(index, indent=2, ensure_ascii=False) + "\n"


def _bulb_colors(color: str) -> str:
    """The fill for a bulb of a color: skipped and black ones are dark."""
    if color == SKIP:
        return 'fill="#2B2B2B" stroke="#555555" stroke-width="1"'
    if color == "#000000":
        return 'fill="#262626"'
    return f'fill="{color}"'


def preview_file(pattern: dict[str, Any]) -> str:
    """Return a picture of a pattern along a strip of lights, as the card draws it.

    Short patterns bulb by bulb, a few times over; long ones once, to scale.
    It holds nothing but checked colors and numbers.
    """
    width, height, edge = 480, 40, 10
    colors, counts = pattern["colors"], pattern["counts"]
    bulbs = sum(counts)
    times = -(-24 // bulbs) if bulbs < 24 else 1
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}"'
        f' viewBox="0 0 {width} {height}">',
        f'<rect width="{width}" height="{height}" rx="10" fill="#141414"/>',
    ]
    if bulbs * times <= 60:
        shown = [color for color, count in zip(colors, counts, strict=True) for _ in range(count)]
        shown *= times
        step = (width - 2 * edge) / len(shown)
        radius = min(9.0, step * 0.38)
        for at, color in enumerate(shown):
            center = edge + step * (at + 0.5)
            parts.append(
                f'<circle cx="{center:.2f}" cy="{height / 2:.1f}" r="{radius:.2f}"'
                f" {_bulb_colors(color)}/>"
            )
    else:
        left = float(edge)
        for color, count in zip(colors, counts, strict=True):
            band = (width - 2 * edge) * count / bulbs
            parts.append(
                f'<rect x="{left:.2f}" y="14" width="{band:.2f}" height="12"'
                f" {_bulb_colors(color)}/>"
            )
            left += band
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def markdown_text(text: str) -> str:
    """Return one line of text that shows as itself in Markdown: no markup, no links."""
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = _MARKUP.sub(r"\\\1", text)
    return _LEADING.sub(r"\1\\", text) if text[:1].isdigit() else _LEADING.sub(r"\\\1", text)


def describe(pattern: dict[str, Any]) -> str:
    """Return a line about how a pattern is made."""
    colors = len([color for color in pattern["colors"] if color != SKIP])
    bulbs = sum(pattern["counts"])
    parts = [
        MODES[pattern["mode"]],
        f"{colors} {'color' if colors == 1 else 'colors'}, "
        f"{bulbs} {'bulb' if bulbs == 1 else 'bulbs'} before it repeats",
    ]
    extras = [key for key in ("snow", "lightning") if pattern.get(key)]
    if extras:
        parts.append(" and ".join(extras).capitalize())
    return " \u00b7 ".join(parts)


def page_file(entries: list[dict[str, Any]]) -> str:
    """Return the gallery's page."""
    lines = [
        "# Pattern gallery",
        "",
        "Patterns Trimlight Edge owners made in the"
        " [pattern designer card](../README.md#-pattern-designer), and shared.",
        "",
        "**To use one:** in the card, tap **Browse the gallery** under the pattern"
        " picker, and open it. Or copy its code from here, and paste it into"
        " **Open a pattern code**.",
        "",
        "**To share one of yours:** open it in the card, tap **Share**, then **Add it"
        " to the gallery**. GitHub opens with the form filled in.",
        "",
        "<!-- Made by scripts/gallery.py from the patterns' own files:"
        " changes made here by hand are lost. -->",
    ]
    if not entries:
        lines += ["", "Nothing has been shared yet. Be the first!"]
    for occasion in OCCASIONS:
        group = [entry for entry in entries if entry["occasion"] == occasion]
        if not group:
            continue
        lines += ["", f"## {occasion}"]
        for entry in group:
            author = entry["author"]
            lines += [
                "",
                f"### {entry['name']}",
                "",
                f"![{entry['name']}](previews/{entry['id']}.svg)",
                "",
            ]
            if entry["description"]:
                lines += [markdown_text(entry["description"]), ""]
            lines += [
                f"{describe(entry['pattern'])} \u00b7 shared by"
                f" [{author}](https://github.com/{author})",
                "",
                "```text",
                share_code(entry),
                "```",
            ]
    return "\n".join(lines) + "\n"


def outputs(entries: list[dict[str, Any]], folder: Path = GALLERY) -> dict[Path, str]:
    """Return every file made from the gallery's patterns, with what it holds."""
    made = {folder / "index.json": index_file(entries), folder / "README.md": page_file(entries)}
    for entry in entries:
        made[folder / "previews" / f"{entry['id']}.svg"] = preview_file(entry["pattern"])
    return made


def stale_previews(entries: list[dict[str, Any]], folder: Path = GALLERY) -> list[Path]:
    """Return the previews of patterns that are not in the gallery."""
    ids = {entry["id"] for entry in entries}
    return sorted(
        path for path in (folder / "previews").glob("*.svg") if path.stem not in ids
    )


def build(folder: Path = GALLERY) -> list[Path]:
    """Make the index, the previews and the page; return the files that changed."""
    entries = load_entries(folder)
    changed: list[Path] = []
    (folder / "previews").mkdir(parents=True, exist_ok=True)
    for path, text in outputs(entries, folder).items():
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8")
            changed.append(path)
    for path in stale_previews(entries, folder):
        path.unlink()
        changed.append(path)
    return changed


def check(folder: Path = GALLERY) -> list[str]:
    """Return what is out of date in the files made from the gallery's patterns."""
    entries = load_entries(folder)
    problems = [
        f"{path.relative_to(folder.parent)} is out of date."
        for path, text in outputs(entries, folder).items()
        if not path.is_file() or path.read_text(encoding="utf-8") != text
    ]
    problems += [
        f"{path.relative_to(folder.parent)} is the preview of no pattern."
        for path in stale_previews(entries, folder)
    ]
    return problems


# --------------------------------------------------------------------------- #
# A pattern shared through the issue form                                       #
# --------------------------------------------------------------------------- #


def read_form(body: str) -> dict[str, str]:
    """Return an issue form's answers by their labels, as GitHub writes them in."""
    # An issue edited or sent from some places has its lines ended in \r\n.
    body = body.replace("\r\n", "\n").replace("\r", "\n")
    answers: dict[str, str] = {}
    found = list(_HEADING.finditer(body))
    for at, heading in enumerate(found):
        end = found[at + 1].start() if at + 1 < len(found) else len(body)
        answer = body[heading.end() : end].strip()
        answers.setdefault(heading.group(1), "" if answer == "_No response_" else answer)
    return answers


def new_id(name: str, entries: list[dict[str, Any]]) -> str:
    """Return a file name for a pattern, made from its name, that no other has."""
    base = re.sub(r"[^a-z0-9]+", "-", name.lower().replace("'", "")).strip("-") or "pattern"
    taken = {entry["id"] for entry in entries} | RESERVED_IDS
    candidate, number = base, 2
    while candidate in taken:
        candidate, number = f"{base}-{number}", number + 1
    return candidate


def entry_from_issue(
    body: str, number: int, author: str, entries: list[dict[str, Any]]
) -> dict[str, Any]:
    """Return the pattern an issue shares, ready for the gallery. Raises Refused."""
    form = read_form(body)
    raw = read_code(form.get(FIELD_CODE, ""))
    problems: list[str] = []
    try:
        pattern = read_pattern(raw)
    except Refused as refused:
        problems.extend(refused.problems)
        pattern = None
    name = tidy_name(raw["name"]) if isinstance(raw.get("name"), str) else ""
    problem = name_problem(name)
    if problem:
        problems.append(problem)
    if not _TICKED.search(form.get(FIELD_SHARING, "")):
        problems.append("Tick the box that says you made the pattern and anyone may use it.")
    if not _LOGIN.fullmatch(author) or number < 1:
        problems.append("The issue's author and number are not known.")
    if problems:
        raise Refused(problems)
    occasion = form.get(FIELD_OCCASION, "").strip()
    entry = {
        "id": new_id(name, entries),
        "name": name,
        "author": author,
        "occasion": occasion if occasion in OCCASIONS else "Other",
        "description": clean_text(form.get(FIELD_DESCRIPTION, ""), MAX_DESCRIPTION),
        "issue": number,
        "pattern": pattern,
    }
    # Read back from its file the way the gallery reads it, so that a pattern
    # the check calls ready is one add_issue can add.
    return read_entry(json.loads(entry_file(entry)), entry["id"])


def _listed(entries: list[dict[str, Any]], number: int) -> dict[str, Any] | None:
    return next((entry for entry in entries if entry.get("issue") == number), None)


def comment_ready(entry: dict[str, Any]) -> str:
    pattern = entry["pattern"]
    return "\n".join([
        MARKER,
        f"**{entry['name']}** is ready for the gallery. Thanks for sharing it!",
        "",
        f"- Occasion: {entry['occasion']}",
        f"- Pattern: {describe(pattern)}, at speed {pattern['speed']}",
        "",
        f"It goes into the [pattern gallery]({PAGE_URL}) once a maintainer labels"
        " this issue `add-to-gallery`.",
        "",
    ])


def comment_refused(refused: Refused) -> str:
    return "\n".join([
        MARKER,
        "This pattern can't go into the gallery yet:",
        "",
        *(f"- {markdown_text(problem)}" for problem in refused.problems),
        "",
        "Edit the issue to fix it, and this comment updates. The surest way to get"
        " the code right is to copy it again from the card: **Share**, then"
        " **Copy code**.",
        "",
    ])


def comment_added(entry: dict[str, Any]) -> str:
    return "\n".join([
        MARKER,
        f"**{entry['name']}** is in the [pattern gallery]({PAGE_URL}) now. Thanks for"
        " sharing it! \U0001f389",
        "",
        "It shows up under **Browse the gallery** in everyone's pattern designer"
        " within a few minutes.",
        "",
    ])


def commit_message(entry: dict[str, Any], author_id: str) -> str:
    author = entry["author"]
    lines = [f"gallery: add {entry['name']}", "", f"Shared in #{entry['issue']} by {author}."]
    if author_id.isdigit():
        lines += ["", f"Co-authored-by: {author} <{author_id}+{author}@users.noreply.github.com>"]
    return "\n".join(lines) + "\n"


def _issue() -> tuple[str, int, str, str]:
    """Return the issue the workflow runs for: its text, number, author and author's id."""
    number = os.environ.get("ISSUE_NUMBER", "")
    return (
        os.environ.get("ISSUE_BODY", ""),
        int(number) if number.isdigit() else 0,
        os.environ.get("ISSUE_AUTHOR", ""),
        os.environ.get("ISSUE_AUTHOR_ID", ""),
    )


def check_issue(comment: Path, folder: Path = GALLERY) -> int:
    """Write the comment that says whether an issue's pattern can go in. Returns 0."""
    body, number, author, _author_id = _issue()
    entries = load_entries(folder)
    listed = _listed(entries, number)
    if listed is not None:
        comment.write_text(comment_added(listed), encoding="utf-8")
        return 0
    try:
        entry = entry_from_issue(body, number, author, entries)
    except Refused as refused:
        comment.write_text(comment_refused(refused), encoding="utf-8")
    else:
        comment.write_text(comment_ready(entry), encoding="utf-8")
    return 0


# What add_issue returns: added, refused, or in the gallery already.
ADDED, REFUSED, PRESENT = 0, 1, 3


def add_issue(comment: Path, message: Path, folder: Path = GALLERY) -> int:
    """Add an issue's pattern to the gallery, and build the rest. See ADDED."""
    body, number, author, author_id = _issue()
    entries = load_entries(folder)
    listed = _listed(entries, number)
    if listed is not None:
        comment.write_text(comment_added(listed), encoding="utf-8")
        return PRESENT
    try:
        entry = entry_from_issue(body, number, author, entries)
    except Refused as refused:
        comment.write_text(comment_refused(refused), encoding="utf-8")
        return REFUSED
    (folder / f"{entry['id']}.json").write_text(entry_file(entry), encoding="utf-8")
    build(folder)
    comment.write_text(comment_added(entry), encoding="utf-8")
    message.write_text(commit_message(entry, author_id), encoding="utf-8")
    return ADDED


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("build", help="make the index, the previews and the page")
    commands.add_parser("check", help="fail if any of them is out of date")
    checking = commands.add_parser("check-issue", help="comment on a shared pattern")
    checking.add_argument("--comment", type=Path, required=True)
    adding = commands.add_parser("add-issue", help="add a shared pattern")
    adding.add_argument("--comment", type=Path, required=True)
    adding.add_argument("--message", type=Path, required=True)
    args = parser.parse_args(argv)

    try:
        if args.command == "build":
            for path in build():
                print(f"wrote {path.relative_to(ROOT)}")
            return 0
        if args.command == "check":
            problems = check()
            for problem in problems:
                print(problem, file=sys.stderr)
            if problems:
                print("Run: python scripts/gallery.py build", file=sys.stderr)
            return 1 if problems else 0
        if args.command == "check-issue":
            return check_issue(args.comment)
        return add_issue(args.comment, args.message)
    except Refused as refused:
        # The gallery's own files are broken: that is for a maintainer to fix.
        for problem in refused.problems:
            print(problem, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
