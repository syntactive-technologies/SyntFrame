"""Tests for the ``transition`` parameter on ``wipe_video``.

Extends the original wipe-only tool with the ``slide``/``smooth`` families
(directional, same travel-direction convention as ``wipe``) and the
direction-independent ``fade``/``dissolve``/``fadeblack``/``fadewhite``/
``fadegrays`` transitions. Renders synthetic outgoing/incoming clips into the
isolated project tree (deliberately different sizes and frame rates, so the
normalisation path is exercised), then drives ``wipe_video`` through the
in-process MCP server. The chosen ``xfade`` transition name is asserted
against the exact FFmpeg argv captured via ``VE_DUMP_ARGV``.

Isolation and fixture generation come from the shared conftest fixtures
(``project_root``, ``media``, ``server``, ``call``, ``call_error``); every
output lands in the session's temporary project tree and is discarded with
it. The original wipe tests live in ``tests/test_wipe_video.py`` (mostly
commented out); this file covers only the new behaviour.

Run: pytest tests/test_transitions.py
"""

from __future__ import annotations

import array
import json
import math
import os
from pathlib import Path
from typing import Any

import pytest

from video_editor import project
from video_editor.media import probe as probe_mod
from video_editor.tools import runner

FIX_OUT = "___trans_out.mp4"  # 2 s, 320x240@25, 440 Hz sine (audio+video)
FIX_IN = "___trans_in.mp4"  # 2 s, 160x120@30, 880 Hz sine (audio+video)
FIX_OUT_POSIX = f"input/footage/{FIX_OUT}"
FIX_IN_POSIX = f"input/footage/{FIX_IN}"

OUT_DEFAULT = "___trans_out_wipe.mp4"
OUT_FADING = "___trans_out_fade.mp4"
OUT_OVERWRITE = "___trans_overwrite.mp4"

DIRECTIONS = (
    "left_to_right",
    "right_to_left",
    "top_to_bottom",
    "bottom_to_top",
)
# ``direction`` names the direction of travel; each family's xfade name
# carries the matching suffix (left_to_right -> *right, top_to_bottom ->
# *down, ...), mirroring the original wipe mapping.
EXPECTED_DIRECTIONAL = {
    "wipe": {
        "left_to_right": "wiperight",
        "right_to_left": "wipeleft",
        "top_to_bottom": "wipedown",
        "bottom_to_top": "wipeup",
    },
    "slide": {
        "left_to_right": "slideright",
        "right_to_left": "slideleft",
        "top_to_bottom": "slidedown",
        "bottom_to_top": "slideup",
    },
    "smooth": {
        "left_to_right": "smoothright",
        "right_to_left": "smoothleft",
        "top_to_bottom": "smoothdown",
        "bottom_to_top": "smoothup",
    },
}
EXPECTED_NONDIECTIONAL = {
    "fade": "fade",
    "dissolve": "dissolve",
    "fadeblack": "fadeblack",
    "fadewhite": "fadewhite",
    "fadegrays": "fadegrays",
}


def _render_with_argv(
    call, tool: str, args: dict[str, Any], tmp_path: Path
) -> tuple[dict[str, Any], list[str]]:
    """Run the tool with ``VE_DUMP_ARGV`` capturing the exact FFmpeg argv."""
    dump = tmp_path / "argv.json"
    old = os.environ.get("VE_DUMP_ARGV")
    os.environ["VE_DUMP_ARGV"] = str(dump)
    try:
        payload = call(tool, args)
    finally:
        if old is None:
            os.environ.pop("VE_DUMP_ARGV", None)
        else:
            os.environ["VE_DUMP_ARGV"] = old
    argv = json.loads(dump.read_text(encoding="utf-8"))
    return payload, argv


def _fc(argv: list[str]) -> str:
    return argv[argv.index("-filter_complex") + 1] if "-filter_complex" in argv else ""


def probe_out(name: str) -> dict[str, Any]:
    return probe_mod.probe_media(project.OUTPUT_DIR / name)


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def clips(media) -> dict[str, Path]:
    """Generate the outgoing/incoming fixture clips (different geometry)."""
    return {
        "out": media.generate(
            [
                "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-shortest",
            ],
            dest="footage",
            name=FIX_OUT,
        ),
        "in": media.generate(
            [
                "-f", "lavfi", "-i", "testsrc=duration=2:size=160x120:rate=30",
                "-f", "lavfi", "-i", "sine=frequency=880:duration=2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-shortest",
            ],
            dest="footage",
            name=FIX_IN,
        ),
    }


# ---------------------------------------------------------------------------
# defaults and mapping
# ---------------------------------------------------------------------------


def test_default_is_wipe_left_to_right(call, tmp_path, clips):
    payload, argv = _render_with_argv(
        call,
        "wipe_video",
        {"outgoing": FIX_OUT_POSIX, "incoming": FIX_IN_POSIX},
        tmp_path,
    )
    assert payload["transition"] == "wipe"
    assert payload["direction"] == "left_to_right"
    assert payload["duration"] == pytest.approx(1.0)
    assert payload["transition_start"] == pytest.approx(1.0)
    assert payload["output"] == f"output/{FIX_OUT[:-4]}_wipe.mp4"
    fc = _fc(argv)
    assert "xfade=transition=wiperight:duration=1.000:offset=1.000[vout]" in fc
    # Normalised onto the outgoing geometry despite the incoming clip
    # being 160x120@30.
    assert "trim=0:2.000,setpts=PTS-STARTPTS,fps=25,scale=320:240:" in fc


@pytest.mark.parametrize("family", sorted(EXPECTED_DIRECTIONAL))
@pytest.mark.parametrize("direction", DIRECTIONS)
def test_directional_transitions(call, tmp_path, family, direction, clips):
    output_name = f"___trans_{family}_{direction}.mp4"
    payload, argv = _render_with_argv(
        call,
        "wipe_video",
        {
            "outgoing": FIX_OUT_POSIX,
            "incoming": FIX_IN_POSIX,
            "transition": family,
            "direction": direction,
            "output_name": output_name,
        },
        tmp_path,
    )
    assert payload["transition"] == family
    assert payload["direction"] == direction
    assert f"xfade=transition={EXPECTED_DIRECTIONAL[family][direction]}:" in _fc(argv)


@pytest.mark.parametrize("transition", sorted(EXPECTED_NONDIECTIONAL))
def test_nondirectional_transitions(call, tmp_path, transition, clips):
    output_name = f"___trans_{transition}.mp4"
    payload, argv = _render_with_argv(
        call,
        "wipe_video",
        {
            "outgoing": FIX_OUT_POSIX,
            "incoming": FIX_IN_POSIX,
            "transition": transition,
            "output_name": output_name,
        },
        tmp_path,
    )
    assert payload["transition"] == transition
    assert payload["direction"] is None
    assert (
        f"xfade=transition={EXPECTED_NONDIECTIONAL[transition]}:"
        f"duration=1.000:offset=1.000[vout]"
    ) in _fc(argv)


def test_nondirectional_ignores_direction(call, tmp_path, clips):
    payload, _argv = _render_with_argv(
        call,
        "wipe_video",
        {
            "outgoing": FIX_OUT_POSIX,
            "incoming": FIX_IN_POSIX,
            "transition": "fade",
            "direction": "not-a-direction",
            "output_name": OUT_FADING,
        },
        tmp_path,
    )
    assert payload["direction"] is None


def test_default_output_name_uses_transition(call, tmp_path, clips):
    payload, _argv = _render_with_argv(
        call,
        "wipe_video",
        {
            "outgoing": FIX_OUT_POSIX,
            "incoming": FIX_IN_POSIX,
            "transition": "dissolve",
        },
        tmp_path,
    )
    assert payload["output"] == f"output/{FIX_OUT[:-4]}_dissolve.mp4"


def test_total_duration_is_out_plus_in_minus_transition(call, tmp_path, clips):
    payload, _argv = _render_with_argv(
        call,
        "wipe_video",
        {
            "outgoing": FIX_OUT_POSIX,
            "incoming": FIX_IN_POSIX,
            "transition": "fade",
            "duration": 0.5,
            "output_name": "___trans_total.mp4",
        },
        tmp_path,
    )
    assert payload["output_duration_seconds"] == pytest.approx(3.5, abs=0.1)
    assert probe_out("___trans_total.mp4")["format"]["duration_seconds"] == pytest.approx(
        3.5, abs=0.1
    )


# ---------------------------------------------------------------------------
# error paths
# ---------------------------------------------------------------------------


def test_bad_transition(call_error, clips):
    text = call_error(
        "wipe_video",
        {
            "outgoing": FIX_OUT_POSIX,
            "incoming": FIX_IN_POSIX,
            "transition": "explosion",
        },
    )
    assert "transition must be one of" in text


def test_bad_direction_for_directional(call_error, clips):
    text = call_error(
        "wipe_video",
        {
            "outgoing": FIX_OUT_POSIX,
            "incoming": FIX_IN_POSIX,
            "transition": "slide",
            "direction": "diagonal",
        },
    )
    assert "direction must be one of" in text


def test_duration_exceeds_shorter_input(call_error, clips):
    text = call_error(
        "wipe_video",
        {
            "outgoing": FIX_OUT_POSIX,
            "incoming": FIX_IN_POSIX,
            "transition": "fade",
            "duration": 2.5,
        },
    )
    assert "exceeds the shorter input" in text


def test_refuses_overwrite(call, call_error, clips):
    args = {
        "outgoing": FIX_OUT_POSIX,
        "incoming": FIX_IN_POSIX,
        "transition": "smooth",
        "output_name": OUT_OVERWRITE,
    }
    call("wipe_video", args)
    text = call_error("wipe_video", args)
    assert "exists" in text


def test_crossfade_keeps_its_loudness(call, clips) -> None:
    payload = call(
        "wipe_video",
        {
            "outgoing": f"input/footage/{FIX_OUT}",
            "incoming": f"input/footage/{FIX_IN}",
            "output_name": "___trans_loudness.mp4",
        },
    )
    raw = project.OUTPUT_DIR / "___trans.raw"
    runner.run_ffmpeg(
        ["-v", "error", "-y", "-i", str(project.PROJECT_ROOT / payload["output"]),
         "-ac", "1", "-ar", "48000", "-f", "s16le", str(raw)],
        timeout=60,
    )
    samples = array.array("h", raw.read_bytes())
    raw.unlink()

    def loudness(start: float) -> float:
        part = samples[int(start * 48000):int((start + 0.1) * 48000)]
        return math.sqrt(sum(value * value for value in part) / len(part))

    # The clips change over between 1 s and 2 s.
    assert loudness(1.45) == pytest.approx(loudness(0.5), rel=0.1)
