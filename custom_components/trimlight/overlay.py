"""Snow and lightning that a controller plays over its saved effects.

A controller keeps one list of overlays (API docs sections 4.10 and 26): each
entry names a kind of overlay, lightning or snow, and the saved effect it is
played over, by the effect's id. Whenever the controller shows that effect,
the overlay plays over it. The API changes the list only as a whole, so
setting the overlays of one effect means sending the list back with the
entries of every other effect as they were.

Nothing here talks to the controller: the light reads the list from its
report and sends what ``with_overlays`` gives back.
"""

from __future__ import annotations

from typing import Any

from .const import OVERLAY_LIGHTNING, OVERLAY_SNOW

# One entry of the list: (overlayType, targetEffect).
Overlay = tuple[int, int]


def _whole_number(value: Any) -> bool:
    """Return True for an int, which a JSON boolean is not."""
    return isinstance(value, int) and not isinstance(value, bool)


def read_overlays(data: dict[str, Any]) -> list[Overlay] | None:
    """Return the overlays a controller's report lists, or None.

    None when the report does not say: it has no ``overlayEffects`` at all
    (the cloud added it to the device detail in version 1.4.0 of the API), or
    an entry Home Assistant cannot read back exactly. Sending the list back
    without what it could not read would take those overlays away, so a list
    that is not read whole is not changed at all.

    A ``null`` list is an empty one: that is how the API takes "no overlays"
    in a request (section 26).
    """
    if "overlayEffects" not in data:
        return None
    entries = data["overlayEffects"]
    if entries is None:
        return []
    if not isinstance(entries, list):
        return None
    overlays: list[Overlay] = []
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        kind = entry.get("overlayType")
        target = entry.get("targetEffect")
        if not _whole_number(kind) or not _whole_number(target):
            return None
        overlays.append((kind, target))
    return overlays


def overlays_on(overlays: list[Overlay], effect_id: Any) -> tuple[bool, bool]:
    """Return whether snow, and whether lightning, play over an effect."""
    kinds = {kind for kind, target in overlays if target == effect_id}
    return OVERLAY_SNOW in kinds, OVERLAY_LIGHTNING in kinds


def with_overlays(
    overlays: list[Overlay], effect_id: int, snow: bool, lightning: bool
) -> list[dict[str, int]]:
    """Return the list to send for an effect to have these overlays.

    The entries of every other effect stay as they are, in their order, and
    so does an entry of this effect that is to stay; one that is to go is
    left out, and one that is new goes at the end. An entry the controller
    lists twice is sent twice, as it was.
    """
    wanted = {OVERLAY_SNOW: snow, OVERLAY_LIGHTNING: lightning}
    kept: list[Overlay] = []
    for kind, target in overlays:
        if target != effect_id or wanted.get(kind, True):
            kept.append((kind, target))
    present = {kind for kind, target in kept if target == effect_id}
    for kind in (OVERLAY_SNOW, OVERLAY_LIGHTNING):
        if wanted[kind] and kind not in present:
            kept.append((kind, effect_id))
    return [{"overlayType": kind, "targetEffect": target} for kind, target in kept]
