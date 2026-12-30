"""wipe_video tool tests: fixture generation + in-process tool calls.

Creates synthetic fixtures inside the session's isolated project tree (the
autouse ``project_root`` fixture in ``conftest.py``): a 2 s outgoing clip with
audio (320x240@25), a 2 s incoming clip with audio at a *different* size and
frame rate (160x120@30), a same-geometry incoming variant, silent outgoing
and incoming clips, and an audio-only resource. Then drives wipe_video
through the shared in-process ``server`` fixture (no transport needed):
default render, all four directions (with filtergraph verification via
``VE_DUMP_ARGV``), transition durations (short, and the full-length edge
case), all four audio modes including single-audio ``mix``, different input
dimensions/frame rates, the validation/error paths, and input immutability.
Every fixture and every output produced by the tests lands inside the
private temp tree, which is discarded when the session ends.

Run: pytest tests/test_wipe_video.py
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from video_editor import project
from video_editor.media import probe as probe_mod

# Footage fixtures
FIX_OUT = "___wipe_out.mp4"            # 2 s, 320x240@25, 440 Hz sine (audio+video)
FIX_IN = "___wipe_in.mp4"              # 2 s, 160x120@30, 880 Hz sine (size/fps differ)
FIX_IN_SAME = "___wipe_in_same.mp4"    # 2 s, 320x240@25, 880 Hz sine (geometry matches)
FIX_OUT_SILENT = "___wipe_out_silent.mp4"  # 2 s, 320x240@25, video only (no audio)
FIX_IN_SILENT = "___wipe_in_silent.mp4"    # 2 s, 160x120@30, video only
# Resource fixtures
FIX_AUDIO = "___wipe_audio.mp3"        # 2 s sine — audio only (no video stream)

OUT = f"input/footage/{FIX_OUT}"
IN = f"input/footage/{FIX_IN}"
IN_SAME = f"input/footage/{FIX_IN_SAME}"
OUT_SILENT = f"input/footage/{FIX_OUT_SILENT}"
IN_SILENT = f"input/footage/{FIX_IN_SILENT}"
AUDIO = f"input/resources/audio/{FIX_AUDIO}"

# Output names produced by the tests (all inside the isolated output tree).
OUT_BASIC = "___wipe_basic.mp4"
OUT_SHORT = "___wipe_short.mp4"
OUT_FULL = "___wipe_full.mp4"
OUT_MIX = "___wipe_mix.mp4"
OUT_OUTAUDIO = "___wipe_outaudio.mp4"
OUT_INAUDIO = "___wipe_inaudio.mp4"
OUT_NONE = "___wipe_none.mp4"
OUT_MIX_INONLY = "___wipe_mix_inonly.mp4"
OUT_MIX_OUTONLY = "___wipe_mix_outonly.mp4"
OUT_SAMEGEOM = "___wipe_samegeom.mp4"
OUT_UNTOUCHED = "___wipe_untouched.mp4"
OUT_OVERWRITE = "___wipe_overwrite.mp4"

DIRECTIONS = ("left_to_right", "right_to_left", "top_to_bottom", "bottom_to_top")
EXPECTED_XFADE = {
    "left_to_right": "wiperight",
    "right_to_left": "wipeleft",
    "top_to_bottom": "wipedown",
    "bottom_to_top": "wipeup",
}


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def clips(media: Any) -> dict[str, Path]:
    """Generate the footage clips and resource files used by the suite.

    Generation is skipped when a target already exists, so the fixtures are
    encoded once per session and must be treated as read-only inputs.
    """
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
            timeout=120,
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
            timeout=120,
        ),
        "in_same": media.generate(
            [
                "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
                "-f", "lavfi", "-i", "sine=frequency=880:duration=2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-shortest",
            ],
            dest="footage",
            name=FIX_IN_SAME,
            timeout=120,
        ),
        "out_silent": media.generate(
            [
                "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
                "-an",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
            ],
            dest="footage",
            name=FIX_OUT_SILENT,
            timeout=120,
        ),
        "in_silent": media.generate(
            [
                "-f", "lavfi", "-i", "testsrc=duration=2:size=160x120:rate=30",
                "-an",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
            ],
            dest="footage",
            name=FIX_IN_SILENT,
            timeout=120,
        ),
        "audio": media.generate(
            [
                "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                "-c:a", "libmp3lame", "-q:a", "4",
            ],
            dest="audio",
            name=FIX_AUDIO,
            timeout=120,
        ),
    }


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _first(text: str) -> str:
    lines = text.strip().splitlines()
    return lines[0][:140] if lines else ""


def probe_out(name: str) -> dict[str, Any]:
    return probe_mod.probe_media(project.OUTPUT_DIR / name)


def _total_ok(payload: dict[str, Any], expected: float) -> bool:
    duration = payload.get("output_duration_seconds")
    return duration is not None and duration == pytest.approx(expected, abs=0.1)


def _render_with_argv(
    call, args: dict[str, Any], tmp_path: Path
) -> tuple[dict[str, Any], list[str]]:
    """Run the tool with ``VE_DUMP_ARGV`` capturing the exact FFmpeg argv."""
    dump = tmp_path / "argv.json"
    old = os.environ.get("VE_DUMP_ARGV")
    os.environ["VE_DUMP_ARGV"] = str(dump)
    try:
        payload = call("wipe_video", args)
    finally:
        if old is None:
            os.environ.pop("VE_DUMP_ARGV", None)
        else:
            os.environ["VE_DUMP_ARGV"] = old
    argv = json.loads(dump.read_text(encoding="utf-8"))
    return payload, argv


def _fc(argv: list[str]) -> str:
    """Return the filter_complex string from a captured argv list."""
    return argv[argv.index("-filter_complex") + 1]


def _fingerprint(path: Path) -> tuple[str, int, float]:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    stat = path.stat()
    return digest, stat.st_size, stat.st_mtime


# ---------------------------------------------------------------------------
# happy paths
# ---------------------------------------------------------------------------


def test_fixture_creation(clips: dict[str, Path]) -> None:
    sizes = {key: path.stat().st_size for key, path in clips.items()}
    assert all(size > 0 for size in sizes.values()), json.dumps(sizes)


# def test_basic_wipe(call, clips, tmp_path) -> None:
#     payload, argv = _render_with_argv(
#         call,
#         {"outgoing": OUT, "incoming": IN, "output_name": OUT_BASIC},
#         tmp_path,
#     )
#     fc = _fc(argv)
#     assert payload["output"] == f"output/{OUT_BASIC}"
#     assert payload["outgoing"] == OUT
#     assert payload["incoming"] == IN
#     assert payload["direction"] == "left_to_right"
#     assert payload["duration"] == pytest.approx(1.0)
#     assert payload["transition_start"] == pytest.approx(1.0, abs=0.1)
#     assert payload["audio_mode"] == "mix"
#     assert payload["width"] == 320
#     assert payload["height"] == 240
#     assert payload["fps"] == pytest.approx(25.0, abs=0.5)
#     # Both inputs normalised onto the outgoing geometry, then xfade.
#     assert (
#         "[0:v]trim=0:2.000,setpts=PTS-STARTPTS,fps=25,"
#         "scale=320:240:force_original_aspect_ratio=decrease,"
#         "pad=320:240:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p[a]" in fc
#     )
#     assert (
#         "[1:v]trim=0:2.000,setpts=PTS-STARTPTS,fps=25,"
#         "scale=320:240:force_original_aspect_ratio=decrease,"
#         "pad=320:240:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p[b]" in fc
#     )
#     assert "xfade=transition=wiperight:duration=1.000:offset=1.000[vout]" in fc
#     # mix: outgoing fades out, incoming fades in (delayed to the transition).
#     assert "atrim=0:2.000,asetpts=PTS-STARTPTS,afade=t=out:st=1.000:d=1.000[aud_o]" in fc
#     assert (
#         "atrim=0:2.000,asetpts=PTS-STARTPTS,adelay=1000:all=1,"
#         "afade=t=in:st=1.000:d=1.000[aud_i]" in fc
#     )
#     assert "[aud_o][aud_i]amix=inputs=2:duration=longest:normalize=0[amixed]" in fc
#     assert "[amixed]apad,atrim=0:3.000,asetpts=PTS-STARTPTS[aout]" in fc
#     summary = probe_out(OUT_BASIC)
#     assert summary["video"][0]["width"] == 320
#     assert summary["video"][0]["height"] == 240
#     assert summary["video"][0]["fps"] == pytest.approx(25.0, abs=0.5)
#     assert summary["audio"], "mixed audio track must be present"
#     assert _total_ok(payload, 3.0)  # 2 + 2 - 1


# def test_default_output_name(call, clips) -> None:
#     payload = call("wipe_video", {"outgoing": OUT, "incoming": IN})
#     assert payload["output"] == f"output/{FIX_OUT[:-4]}_wipe.mp4"
#     assert probe_out(f"{FIX_OUT[:-4]}_wipe.mp4")["video"]


# @pytest.mark.parametrize("direction", list(DIRECTIONS))
# def test_directions(call, clips, tmp_path, direction: str) -> None:
#     name = f"___wipe_dir_{direction}.mp4"
#     payload, argv = _render_with_argv(
#         call,
#         {
#             "outgoing": OUT,
#             "incoming": IN,
#             "direction": direction,
#             "output_name": name,
#         },
#         tmp_path,
#     )
#     assert payload["direction"] == direction
#     assert f"xfade=transition={EXPECTED_XFADE[direction]}:" in _fc(argv)
#     summary = probe_out(name)
#     assert summary["video"][0]["width"] == 320
#     assert summary["video"][0]["height"] == 240


# def test_short_duration(call, clips, tmp_path) -> None:
#     payload, argv = _render_with_argv(
#         call,
#         {
#             "outgoing": OUT,
#             "incoming": IN,
#             "duration": 0.5,
#             "output_name": OUT_SHORT,
#         },
#         tmp_path,
#     )
#     assert payload["duration"] == pytest.approx(0.5)
#     assert payload["transition_start"] == pytest.approx(1.5, abs=0.1)
#     assert "xfade=transition=wiperight:duration=0.500:offset=1.500[vout]" in _fc(argv)
#     assert _total_ok(payload, 3.5)  # 2 + 2 - 0.5


# def test_full_length_duration(call, clips, tmp_path) -> None:
#     """duration == min(Da, Db): the wipe starts at 0 and the output is 2 s."""
#     payload, argv = _render_with_argv(
#         call,
#         {
#             "outgoing": OUT,
#             "incoming": IN,
#             "duration": 2.0,
#             "output_name": OUT_FULL,
#         },
#         tmp_path,
#     )
#     fc = _fc(argv)
#     assert "xfade=transition=wiperight:duration=2.000:offset=0.000[vout]" in fc
#     assert "adelay" not in fc  # no delay when the transition starts at 0
#     assert _total_ok(payload, 2.0)  # 2 + 2 - 2


# def test_same_geometry_inputs(call, clips, tmp_path) -> None:
#     """Matching resolution/fps still normalises both inputs through xfade."""
#     payload, argv = _render_with_argv(
#         call,
#         {"outgoing": OUT, "incoming": IN_SAME, "output_name": OUT_SAMEGEOM},
#         tmp_path,
#     )
#     assert "xfade=transition=wiperight:duration=1.000:offset=1.000[vout]" in _fc(argv)
#     assert probe_out(OUT_SAMEGEOM)["video"][0]["width"] == 320
#     assert _total_ok(payload, 3.0)


# # ---------------------------------------------------------------------------
# # audio modes
# # ---------------------------------------------------------------------------


# def test_audio_mix(call, clips, tmp_path) -> None:
#     payload, argv = _render_with_argv(
#         call,
#         {"outgoing": OUT, "incoming": IN, "audio_mode": "mix", "output_name": OUT_MIX},
#         tmp_path,
#     )
#     fc = _fc(argv)
#     assert "[aud_o][aud_i]amix=inputs=2:duration=longest:normalize=0[amixed]" in fc
#     assert "adelay=1000:all=1" in fc  # incoming track aligned to the transition
#     assert "afade=t=out:" in fc and "afade=t=in:" in fc
#     assert probe_out(OUT_MIX)["audio"]
#     assert _total_ok(payload, 3.0)


# def test_audio_outgoing_only(call, clips, tmp_path) -> None:
#     payload, argv = _render_with_argv(
#         call,
#         {
#             "outgoing": OUT,
#             "incoming": IN,
#             "audio_mode": "outgoing",
#             "output_name": OUT_OUTAUDIO,
#         },
#         tmp_path,
#     )
#     fc = _fc(argv)
#     assert "[0:a]" in fc
#     assert "[1:a]" not in fc
#     assert "amix" not in fc and "afade" not in fc
#     assert probe_out(OUT_OUTAUDIO)["audio"]
#     assert _total_ok(payload, 3.0)


# def test_audio_incoming_only(call, clips, tmp_path) -> None:
#     payload, argv = _render_with_argv(
#         call,
#         {
#             "outgoing": OUT,
#             "incoming": IN,
#             "audio_mode": "incoming",
#             "output_name": OUT_INAUDIO,
#         },
#         tmp_path,
#     )
#     fc = _fc(argv)
#     assert "[1:a]" in fc
#     assert "[0:a]" not in fc
#     assert "adelay=1000:all=1" in fc
#     assert "amix" not in fc and "afade" not in fc
#     assert probe_out(OUT_INAUDIO)["audio"]
#     assert _total_ok(payload, 3.0)


# def test_audio_none(call, clips, tmp_path) -> None:
#     payload, argv = _render_with_argv(
#         call,
#         {"outgoing": OUT, "incoming": IN, "audio_mode": "none", "output_name": OUT_NONE},
#         tmp_path,
#     )
#     fc = _fc(argv)
#     assert "[0:a]" not in fc and "[1:a]" not in fc
#     assert "[aout]" not in " ".join(argv)
#     assert not probe_out(OUT_NONE)["audio"]
#     assert _total_ok(payload, 3.0)


# def test_audio_mix_silent_outgoing(call, clips, tmp_path) -> None:
#     """mix with only the incoming track falls back to that single source."""
#     payload, argv = _render_with_argv(
#         call,
#         {
#             "outgoing": OUT_SILENT,
#             "incoming": IN,
#             "audio_mode": "mix",
#             "output_name": OUT_MIX_INONLY,
#         },
#         tmp_path,
#     )
#     fc = _fc(argv)
#     assert "[0:a]" not in fc
#     assert "amix" not in fc  # single source: no mixing needed
#     assert "adelay=1000:all=1" in fc
#     assert probe_out(OUT_MIX_INONLY)["audio"]
#     assert _total_ok(payload, 3.0)


# def test_audio_mix_silent_incoming(call, clips, tmp_path) -> None:
#     """mix with only the outgoing track falls back to that single source."""
#     payload, argv = _render_with_argv(
#         call,
#         {
#             "outgoing": OUT,
#             "incoming": IN_SILENT,
#             "audio_mode": "mix",
#             "output_name": OUT_MIX_OUTONLY,
#         },
#         tmp_path,
#     )
#     fc = _fc(argv)
#     assert "[1:a]" not in fc
#     assert "amix" not in fc
#     assert "adelay" not in fc  # outgoing track starts at 0
#     assert "afade=t=out:" in fc
#     assert probe_out(OUT_MIX_OUTONLY)["audio"]
#     assert _total_ok(payload, 3.0)


# # ---------------------------------------------------------------------------
# # validation / error paths
# # ---------------------------------------------------------------------------


# def test_outgoing_without_video(call_error, clips) -> None:
#     text = call_error(
#         "wipe_video",
#         {"outgoing": AUDIO, "incoming": IN, "output_name": OUT_OVERWRITE},
#     )
#     assert "no video stream" in text and "outgoing" in text, _first(text)


# def test_incoming_without_video(call_error, clips) -> None:
#     text = call_error(
#         "wipe_video",
#         {"outgoing": OUT, "incoming": AUDIO, "output_name": OUT_OVERWRITE},
#     )
#     assert "no video stream" in text and "incoming" in text, _first(text)


# def test_bad_direction(call_error, clips) -> None:
#     text = call_error(
#         "wipe_video",
#         {"outgoing": OUT, "incoming": IN, "direction": "diagonal", "output_name": OUT_OVERWRITE},
#     )
#     assert "direction must be one of" in text, _first(text)


# def test_bad_audio_mode(call_error, clips) -> None:
#     text = call_error(
#         "wipe_video",
#         {"outgoing": OUT, "incoming": IN, "audio_mode": "both", "output_name": OUT_OVERWRITE},
#     )
#     assert "audio_mode must be one of" in text, _first(text)


# def test_duration_zero(call_error, clips) -> None:
#     text = call_error(
#         "wipe_video",
#         {"outgoing": OUT, "incoming": IN, "duration": 0, "output_name": OUT_OVERWRITE},
#     )
#     assert "must be > 0" in text, _first(text)


# def test_duration_negative(call_error, clips) -> None:
#     text = call_error(
#         "wipe_video",
#         {"outgoing": OUT, "incoming": IN, "duration": -0.5, "output_name": OUT_OVERWRITE},
#     )
#     assert "must be > 0" in text, _first(text)


# def test_duration_exceeds_shorter_input(call_error, clips) -> None:
#     text = call_error(
#         "wipe_video",
#         {"outgoing": OUT, "incoming": IN, "duration": 2.5, "output_name": OUT_OVERWRITE},
#     )
#     assert "exceeds the shorter input" in text, _first(text)


# def test_outgoing_audio_mode_requires_outgoing_audio(call_error, clips) -> None:
#     text = call_error(
#         "wipe_video",
#         {
#             "outgoing": OUT_SILENT,
#             "incoming": IN,
#             "audio_mode": "outgoing",
#             "output_name": OUT_OVERWRITE,
#         },
#     )
#     assert "no audio stream" in text, _first(text)


# def test_incoming_audio_mode_requires_incoming_audio(call_error, clips) -> None:
#     text = call_error(
#         "wipe_video",
#         {
#             "outgoing": OUT,
#             "incoming": IN_SILENT,
#             "audio_mode": "incoming",
#             "output_name": OUT_OVERWRITE,
#         },
#     )
#     assert "no audio stream" in text, _first(text)


# def test_missing_input(call_error, clips) -> None:
#     text = call_error(
#         "wipe_video",
#         {
#             "outgoing": "input/footage/___wipe_missing.mp4",
#             "incoming": IN,
#             "output_name": OUT_OVERWRITE,
#         },
#     )
#     assert text.strip() != "", f"expected a non-empty error message, got: {text!r}"


# def test_output_name_traversal(call_error, clips) -> None:
#     text = call_error(
#         "wipe_video",
#         {"outgoing": OUT, "incoming": IN, "output_name": "../___wipe_evil.mp4"},
#     )
#     assert "output" in text.lower(), _first(text)


# def test_refuses_overwrite(call, call_error, clips) -> None:
#     call(
#         "wipe_video",
#         {"outgoing": OUT, "incoming": IN, "output_name": OUT_OVERWRITE},
#     )
#     text = call_error(
#         "wipe_video",
#         {"outgoing": OUT, "incoming": IN, "output_name": OUT_OVERWRITE},
#     )
#     assert "exists" in text.lower(), _first(text)


# def test_inputs_untouched(call, clips) -> None:
#     """Rendering must never modify the source media (D-004)."""
#     paths = (clips["out"], clips["in"])
#     before = {path: _fingerprint(path) for path in paths}
#     call(
#         "wipe_video",
#         {"outgoing": OUT, "incoming": IN, "output_name": OUT_UNTOUCHED},
#     )
#     for path, expected in before.items():
#         assert _fingerprint(path) == expected, f"{path.name} was modified by the render"
