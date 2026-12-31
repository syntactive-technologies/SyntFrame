"""Transition names shared by ``wipe_video`` and timeline projects.

Maps the public names to transitions of FFmpeg's ``xfade`` filter.
"""

from __future__ import annotations

from typing import Any

DIRECTIONS = (
    "left_to_right",
    "right_to_left",
    "top_to_bottom",
    "bottom_to_top",
)
# ``direction`` is the direction of travel, and the xfade name carries the
# matching suffix: ``wiperight`` reveals the incoming clip from the left edge
# and ``slideright`` slides it in from the left, both moving right.
DIRECTIONAL = {
    family: {
        "left_to_right": f"{family}right",
        "right_to_left": f"{family}left",
        "top_to_bottom": f"{family}down",
        "bottom_to_top": f"{family}up",
    }
    for family in ("wipe", "slide", "smooth")
}
# ``direction`` does not apply to these.
NON_DIRECTIONAL = ("fade", "dissolve", "fadeblack", "fadewhite", "fadegrays")
TRANSITIONS = (*DIRECTIONAL, *NON_DIRECTIONAL)


def resolve(transition: Any, direction: Any) -> tuple[str, str | None]:
    """Return the xfade name and the direction, None where it does not apply.

    Raises ValueError for an unknown transition or direction.
    """
    if transition not in TRANSITIONS:
        raise ValueError(
            f"transition must be one of {', '.join(TRANSITIONS)}, "
            f"got {transition!r}"
        )
    if transition in NON_DIRECTIONAL:
        return transition, None
    if direction not in DIRECTIONS:
        raise ValueError(
            f"direction must be one of {', '.join(DIRECTIONS)}, "
            f"got {direction!r}"
        )
    return DIRECTIONAL[transition][direction], direction
