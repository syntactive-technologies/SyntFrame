"""Find natural places to cut: shot changes and pauses in the sound.

``find_cut_points`` is read-only. Shot changes come from FFmpeg's ``scdet``
filter on a small copy of the picture; pauses are the gaps between the
stretches of sound that music ducking also uses (:mod:`.ducking`), so quiet
room noise counts as a pause.
"""

from __future__ import annotations

import math
import re
from fractions import Fraction
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import timing
from . import ducking
from .common import _probe_summary, _rel, _resolve_input, _run_ffmpeg_or_raise

# scdet scores: hard cuts reach 7 even between similar shots, while pans,
# fades and dissolves stay below 5.
_DEFAULT_THRESHOLD = 7.0
_ANALYSIS_WIDTH = 320
_MAX_ENTRIES = 500  # per list, to keep the answer readable

_FRAME_RE = re.compile(
    r"pts_time:(?P<time>[\d.]+).*?lavfi\.scd\.score=(?P<score>[\d.]+)", re.DOTALL
)


def _number(value: float, label: str, low: float, high: float) -> float:
    if not math.isfinite(value) or not low <= value <= high:
        raise ToolError(f"{label} must be between {low:g} and {high:g}, got {value!r}")
    return float(value)


def _scene_changes(
    source: Path, fps: Fraction | None, threshold: float
) -> list[dict[str, Any]]:
    report = _run_ffmpeg_or_raise([
        "-hide_banner", "-loglevel", "error", "-i", str(source), "-map", "0:v:0",
        "-vf",
        f"scale={_ANALYSIS_WIDTH}:-2,scdet=threshold={threshold:g},"
        "metadata=select:key=lavfi.scd.time,metadata=print:file=-",
        "-f", "null", "-",
    ])
    changes = []
    for block in re.split(r"^frame:", report, flags=re.MULTILINE)[1:]:
        match = _FRAME_RE.search(block)
        if match and float(match["time"]) > 0:
            time = float(match["time"])
            changes.append({
                "time": round(time, 3),
                # The last frame / fps that is not past the cut: a timeline
                # trim there starts on the new shot, also when the picture
                # starts a little after 0. The margin covers rounded times.
                "frame": math.floor(time * fps + 0.1) if fps else None,
                "score": round(float(match["score"]), 1),
            })
    return changes


def _pauses(
    source: Path, duration: float, min_pause: float
) -> list[dict[str, float]]:
    # Sound is measured in short windows; allow for half of one.
    shortest = min_pause - ducking.WINDOW / 2
    sounds = ducking.find_sound(source, bridge=shortest)
    edges = [0.0, *(edge for sound in sounds for edge in sound), duration]
    return [
        {
            "start": round(start, 2),
            "end": round(end, 2),
            "duration": round(end - start, 2),
        }
        for start, end in zip(edges[::2], edges[1::2])
        if end - start > shortest
    ]


def register(server: MCPServer) -> None:
    """Register ``find_cut_points`` on *server*."""

    @server.tool(
        name="find_cut_points",
        title="Find cut points",
        description=(
            "Find natural places to cut in a video or audio file: shot "
            "changes in the picture and pauses in the sound. Read-only. "
            "scene_changes lists {time, frame, score}: time (seconds) and "
            "frame (the file's own frame number, usable as source_in_frame "
            "in a timeline) are the first frame of the new shot; a higher "
            "score is a clearer cut. Only hard cuts are found, not fades or "
            "dissolves, and a camera flash can be reported as a cut. pauses "
            "lists {start, end, duration} in seconds, including silence at "
            "the beginning and end. When cutting speech at a pause, stay "
            "about 0.1 s inside it, since soft word endings can fall in the "
            "pause. min_pause (0.2-60, default 0.5) is the shortest pause to "
            "report; scene_threshold (1-100, default 7) is the lowest score "
            "to report, lower finds more. scene_changes is null without a "
            "picture and pauses is null without sound. The path must live "
            "under input/footage/, input/resources/<category>/, or output/."
        ),
    )
    def find_cut_points(
        path: str,
        min_pause: float = 0.5,
        scene_threshold: float = _DEFAULT_THRESHOLD,
    ) -> dict[str, Any]:
        min_pause = _number(min_pause, "min_pause", 0.2, 60)
        threshold = _number(scene_threshold, "scene_threshold", 1, 100)
        resolved = _resolve_input(path)
        summary = _probe_summary(resolved)
        duration = summary["format"].get("duration_seconds")
        if duration is None or not (summary["video"] or summary["audio"]):
            raise ToolError(
                f"{resolved.name} is not a video or audio file with a known duration"
            )

        changes = pauses = None
        if summary["video"]:
            video = summary["video"][0]
            rate = timing.source_rate(video.get("fps"), video.get("fps_rational"))
            changes = _scene_changes(resolved, rate, threshold)
        if summary["audio"]:
            pauses = _pauses(resolved, duration, min_pause)
        return {
            "input": _rel(resolved),
            "duration_seconds": duration,
            "scene_change_count": None if changes is None else len(changes),
            "scene_changes": changes and changes[:_MAX_ENTRIES],
            "pause_count": None if pauses is None else len(pauses),
            "pauses": pauses and pauses[:_MAX_ENTRIES],
            "truncated": max(len(changes or ()), len(pauses or ())) > _MAX_ENTRIES,
        }
