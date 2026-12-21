"""Effect tools (M4+): extract_thumbnail, preview_frames, apply_color,
set_volume, fade, scale_video, crop_video, apply_blur, apply_sharpen,
combine_effects.

Every tool renders into ``output/`` only and never overwrites an existing file
(DECISIONS.md D-003); inputs resolve through ``project.resolve_chain_input``
(D-005, D-020: inputs may be footage, resources, or earlier renders under
``output/``). Every FFmpeg call goes through ``media.ffmpeg`` (D-001) and
anticipated failures surface as ``ToolError`` with actionable messages
(D-004).

Render strategy (see DECISIONS.md D-013):

* ``extract_thumbnail`` grabs a single frame at ``time_seconds`` as a PNG —
  no video re-encode, the frame is written once with ``-frames:v 1``;
* ``preview_frames`` extracts one frame per timestamp and tiles them into a
  single contact-sheet PNG via one ``xstack`` filtergraph — also no video
  re-encode (the graph output is capped at one frame);
* ``apply_color`` (``eq`` filter), ``fade`` (``fade``/``afade`` filters),
  ``scale_video`` (``scale`` filter), ``apply_blur`` (``gblur`` filter) and
  ``apply_sharpen`` (``unsharp`` filter) re-encode video through an FFmpeg
  filtergraph (libx264 CRF 18 + AAC 192k, ``-pix_fmt yuv420p`` for encoder
  safety) while preserving any audio stream;
* ``crop_video`` (``crop`` filter plus an optional ``scale`` rescale) joins
  the re-encoding family; the crop box is validated against the probed frame
  size before rendering;
* ``set_volume`` stream-copies the video (``-c:v copy``) and re-encodes only
  the audio (``volume`` filter + AAC), so a volume change never degrades the
  picture.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import asset_registry
from .common import (
    _AUDIO_ARGS,
    _FASTSTART,
    _VIDEO_ARGS,
    _probe_duration,
    _probe_summary,
    _rel,
    _render_result,
    _resolve_input,
    _resolve_output,
    _run_ffmpeg_or_raise,
)

# eq filter ranges (ffmpeg -h filter=eq): brightness is an offset in
# [-1, 1]; contrast and saturation are multipliers around 1.0. saturation=0
# yields grayscale.
_EQ_RANGES = {
    "brightness": (-1.0, 1.0),
    "contrast": (0.0, 2.0),
    "saturation": (0.0, 3.0),
}


def _default_name(resolved: Path, suffix: str, ext: str = ".mp4") -> str:
    return f"{resolved.stem}_{suffix}{ext}"


def _check_finite(name: str, value: float) -> None:
    if not math.isfinite(value):
        raise ToolError(f"{name} must be a finite number, got {value!r}")


def _as_dimension(name: str, value: Any) -> int | None:
    """Coerce a scale dimension to a positive int, rejecting fractions."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ToolError(f"{name} must be an integer, got {value!r}")
    try:
        coerced = int(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be an integer, got {value!r}") from None
    if coerced != value:
        raise ToolError(f"{name} must be a whole number, got {value!r}")
    if coerced < 2:
        raise ToolError(f"{name} must be >= 2, got {coerced}")
    return coerced


def _as_offset(name: str, value: Any) -> int:
    """Coerce a crop offset to a non-negative int, rejecting fractions."""
    if isinstance(value, bool):
        raise ToolError(f"{name} must be an integer, got {value!r}")
    try:
        coerced = int(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be an integer, got {value!r}") from None
    if coerced != value:
        raise ToolError(f"{name} must be a whole number, got {value!r}")
    if coerced < 0:
        raise ToolError(f"{name} must be >= 0, got {coerced}")
    return coerced


def _scale_filter(width: int | None, height: int | None) -> str:
    """Build a ``scale`` filter; the missing dimension keeps the aspect ratio
    and is forced even (``-2``) for H.264 compatibility."""
    if width is None:
        return f"scale=-2:{height}"
    if height is None:
        return f"scale={width}:-2"
    return f"scale={width}:{height}"


# Effect-spec builders for combine_effects: each turns one validated effect
# object into its FFmpeg filter fragment. They live next to the standalone
# tools so the filter syntax and value ranges stay defined in one place.

_EFFECT_TYPES: tuple[str, ...] = (
    "color", "fade", "scale", "volume", "blur", "sharpen"
)


def _build_color_filter(spec: dict[str, Any]) -> str:
    brightness = float(spec.get("brightness", 0.0))
    contrast = float(spec.get("contrast", 1.0))
    saturation = float(spec.get("saturation", 1.0))
    for name, value in (
        ("brightness", brightness),
        ("contrast", contrast),
        ("saturation", saturation),
    ):
        _check_finite(name, value)
        low, high = _EQ_RANGES[name]
        if not low <= value <= high:
            raise ToolError(
                f"color.{name} must be between {low} and {high}, got {value}"
            )
    return (
        f"eq=brightness={brightness}:contrast={contrast}:"
        f"saturation={saturation}"
    )


def _build_scale_filter(spec: dict[str, Any]) -> str:
    width = _as_dimension("scale.width", spec.get("width"))
    height = _as_dimension("scale.height", spec.get("height"))
    if width is None and height is None:
        raise ToolError("scale effect needs at least one of width or height")
    if width is None:
        return f"scale=-2:{height}"
    if height is None:
        return f"scale={width}:-2"
    return f"scale={width}:{height}"


def _build_volume_filter(spec: dict[str, Any]) -> str:
    volume = float(spec.get("volume", 1.0))
    _check_finite("volume", volume)
    if volume < 0:
        raise ToolError(f"volume must be >= 0, got {volume}")
    return f"volume={volume}"


# gblur sigma (blur strength in pixels): must be > 0 — a zero sigma is a no-op
# the caller can express by simply not applying blur — and capped at 100,
# beyond which the result is dominated by encoding noise rather than visible
# blur.
_BLUR_SIGMA_MAX = 100.0


def _check_blur_sigma(name: str, value: Any) -> float:
    try:
        sigma = float(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be a number, got {value!r}") from None
    _check_finite(name, sigma)
    if not 0 < sigma <= _BLUR_SIGMA_MAX:
        raise ToolError(
            f"{name} must be > 0 and <= {_BLUR_SIGMA_MAX:g}, got {value}"
        )
    return sigma


def _build_blur_filter(spec: dict[str, Any]) -> str:
    sigma = _check_blur_sigma("blur.sigma", spec.get("sigma", 5.0))
    return f"gblur=sigma={sigma}"


# unsharp luma_amount (sharpen strength): must be > 0 — a zero amount is a
# no-op the caller can express by simply not applying sharpen — and capped at
# 5, the upper limit of this FFmpeg build's luma_amount range. Negative
# amounts blur, which is apply_blur's job.
_SHARPEN_AMOUNT_MAX = 5.0


def _check_sharpen_amount(name: str, value: Any) -> float:
    try:
        amount = float(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be a number, got {value!r}") from None
    _check_finite(name, amount)
    if not 0 < amount <= _SHARPEN_AMOUNT_MAX:
        raise ToolError(
            f"{name} must be > 0 and <= {_SHARPEN_AMOUNT_MAX:g}, got {value}"
        )
    return amount


def _build_sharpen_filter(spec: dict[str, Any]) -> str:
    amount = _check_sharpen_amount("sharpen.amount", spec.get("amount", 1.0))
    # Fixed 5x5 luma kernel (FFmpeg's unsharp defaults), luma only:
    # sharpening chroma would add color fringing around edges.
    return f"unsharp=luma_msize_x=5:luma_msize_y=5:luma_amount={amount}"


def register(server: MCPServer) -> None:
    """Register the effect tools on *server* (called from create_server)."""

    @server.tool(
        name="extract_thumbnail",
        title="Extract thumbnail",
        description=(
            "Grab a single frame from an input media file and save it as a "
            "PNG in output/. 'time_seconds' selects the frame (default 1.0, "
            "clamped to the input duration); pass null to use the default. "
            "Inputs must live under input/footage/ or "
            "input/resources/<category>/. Output is a bare filename inside "
            "output/ (default: <input stem>_thumb.png) and is never "
            "overwritten."
        ),
    )
    def extract_thumbnail(
        input: str,
        time_seconds: float | None = None,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        if time_seconds is None:
            moment = 1.0
        else:
            _check_finite("time_seconds", time_seconds)
            if time_seconds < 0:
                raise ToolError(f"time_seconds must be >= 0, got {time_seconds}")
            moment = float(time_seconds)

        summary = _probe_summary(resolved)
        duration = summary["format"].get("duration_seconds")
        if duration is not None:
            moment = min(moment, duration)
            # Seeking to exactly the end lands past the final frame on some
            # FFmpeg builds, so back off by one frame step to guarantee a
            # frame is always grabbed when clamping near/after the end.
            video = summary.get("video") or []
            fps = video[0].get("fps") if video else None
            frame_step = 1.0 / fps if fps else 0.04
            moment = min(moment, max(0.0, duration - frame_step))

        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "thumb", ".png")
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-ss", f"{moment:.6f}", "-i", str(resolved),
            "-frames:v", "1",
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        asset_registry.register_render(out_path, [resolved], tool="extract_thumbnail")
        return {
            "input": _rel(resolved),
            "output": _rel(out_path),
            "output_size_bytes": out_path.stat().st_size,
            "time_seconds": moment,
        }

    @server.tool(
        name="preview_frames",
        title="Preview frames",
        description=(
            "Extract one frame per timestamp from an input video and tile "
            "them into a single contact-sheet PNG in output/ — no video "
            "re-encode. 'timestamps' is a non-empty list of seconds; each "
            "value must be finite and >= 0, and values at or past the end "
            "are clamped to the last frame. Every tile is scaled to "
            "'tile_width' pixels (default 480, >= 2) keeping the source "
            "aspect ratio, and arranged row by row; 'columns' sets how many "
            "tiles per row (default: up to 4). Inputs must live under "
            "input/footage/ or input/resources/<category>/. Output is a "
            "bare filename inside output/ (default: <input stem>_preview."
            "png) and is never overwritten."
        ),
    )
    def preview_frames(
        input: str,
        timestamps: list[float],
        tile_width: int = 480,
        columns: int | None = None,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        if not isinstance(timestamps, list) or not timestamps:
            raise ToolError("timestamps must be a non-empty list of seconds")
        moments: list[float] = []
        for index, raw in enumerate(timestamps):
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                raise ToolError(f"timestamps[{index}] must be a number, got {raw!r}")
            _check_finite(f"timestamps[{index}]", float(raw))
            if raw < 0:
                raise ToolError(f"timestamps[{index}] must be >= 0, got {raw}")
            moments.append(float(raw))

        tile = _as_dimension("tile_width", tile_width)
        summary = _probe_summary(resolved)
        video = summary.get("video") or []
        if not video:
            raise ToolError(f"{input!r} has no video stream to preview")
        src_width = video[0].get("width")
        src_height = video[0].get("height")
        if not src_width or not src_height:
            raise ToolError(f"could not determine the frame size of {input!r}")
        # scale=tile:-2 forces the height even; mirror that here so the
        # xstack layout rows line up exactly.
        tile_height = max(2, int(tile * src_height / src_width) // 2 * 2)

        duration = summary["format"].get("duration_seconds")
        clamped = False
        if duration is not None:
            fps = video[0].get("fps")
            frame_step = 1.0 / fps if fps else 0.04
            limit = max(0.0, duration - frame_step)
            for index, moment in enumerate(moments):
                if moment > limit:
                    moments[index] = limit
                    clamped = True

        if columns is None:
            grid_columns = min(len(moments), 4)
        else:
            if isinstance(columns, bool):
                raise ToolError(f"columns must be an integer, got {columns!r}")
            try:
                grid_columns = int(columns)
            except (TypeError, ValueError):
                raise ToolError(f"columns must be an integer, got {columns!r}") from None
            if grid_columns != columns or grid_columns < 1:
                raise ToolError(f"columns must be an integer >= 1, got {columns!r}")
        rows = -(-len(moments) // grid_columns)

        if len(moments) == 1:
            graph = f"[0:v]scale={tile}:-2,setsar=1[out]"
        else:
            parts = [
                f"[{index}:v]scale={tile}:-2,setsar=1[v{index}]"
                for index in range(len(moments))
            ]
            labels = "".join(f"[v{index}]" for index in range(len(moments)))
            layout = "|".join(
                f"{(index % grid_columns) * tile}_{(index // grid_columns) * tile_height}"
                for index in range(len(moments))
            )
            parts.append(f"{labels}xstack=inputs={len(moments)}:layout={layout}[out]")
            graph = ";".join(parts)

        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "preview", ".png")
        )
        argv = ["-hide_banner", "-loglevel", "error", "-n"]
        for moment in moments:
            argv += ["-ss", f"{moment:.6f}", "-i", str(resolved)]
        argv += [
            "-filter_complex", graph,
            "-map", "[out]",
            "-frames:v", "1",
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        asset_registry.register_render(out_path, [resolved], tool="preview_frames")
        return {
            "input": _rel(resolved),
            "output": _rel(out_path),
            "output_size_bytes": out_path.stat().st_size,
            "timestamps": moments,
            "clamped_to_duration": clamped,
            "tile_width": tile,
            "tile_height": tile_height,
            "columns": grid_columns,
            "rows": rows,
        }

    @server.tool(
        name="apply_color",
        title="Apply color adjustment",
        description=(
            "Adjust brightness, contrast, and/or saturation of an input "
            "video via the FFmpeg eq filter and render into output/. "
            "brightness is in [-1, 1] (default 0), contrast in [0, 2] "
            "(default 1), saturation in [0, 3] (default 1); saturation=0 "
            "gives grayscale. The video is re-encoded (libx264 CRF 18 + AAC "
            "192k) and any audio stream is preserved. Inputs must live under "
            "input/footage/ or input/resources/<category>/. Output is a bare "
            "filename inside output/ (default: <input stem>_color.mp4) and "
            "is never overwritten."
        ),
    )
    def apply_color(
        input: str,
        brightness: float = 0.0,
        contrast: float = 1.0,
        saturation: float = 1.0,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        for name, value in (
            ("brightness", brightness),
            ("contrast", contrast),
            ("saturation", saturation),
        ):
            _check_finite(name, value)
            low, high = _EQ_RANGES[name]
            if not low <= value <= high:
                raise ToolError(
                    f"{name} must be between {low} and {high}, got {value}"
                )

        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "color")
        )
        filt = (
            f"eq=brightness={brightness}:contrast={contrast}:"
            f"saturation={saturation}"
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-vf", filt,
            "-map", "0:v:0", "-map", "0:a:0?",
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
            *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        return _render_result(resolved, out_path, tool="apply_color")

    @server.tool(
        name="set_volume",
        title="Set audio volume",
        description=(
            "Scale the audio volume of an input video by a factor and render "
            "into output/. volume is a multiplier: 1.0 keeps the original "
            "level, 0.5 halves it, 0 mutes, 2.0 doubles it (must be >= 0). "
            "The video stream is copied unchanged; only the audio is "
            "re-encoded (AAC 192k). The input must contain an audio stream. "
            "Inputs must live under input/footage/ or "
            "input/resources/<category>/. Output is a bare filename inside "
            "output/ (default: <input stem>_volume.mp4) and is never "
            "overwritten."
        ),
    )
    def set_volume(
        input: str, volume: float, output_name: str | None = None
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        _check_finite("volume", volume)
        if volume < 0:
            raise ToolError(f"volume must be >= 0, got {volume}")

        summary = _probe_summary(resolved)
        if not summary["audio"]:
            raise ToolError(
                f"{input!r} has no audio stream; set_volume needs an audio "
                "track"
            )

        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "volume")
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-map", "0:v:0", "-map", "0:a:0",
            "-c:v", "copy",
            "-af", f"volume={volume}",
            *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        return _render_result(resolved, out_path, tool="set_volume")

    @server.tool(
        name="fade",
        title="Fade video in/out",
        description=(
            "Fade an input video (and its audio, when present) in and/or out "
            "and render into output/. fade_in starts at 0s and fade_out ends "
            "at the input's duration; both are durations in seconds and must "
            "be >= 0 and no longer than the input, with at least one > 0. "
            "The video is re-encoded (libx264 CRF 18 + AAC 192k). Inputs must "
            "live under input/footage/ or input/resources/<category>/. "
            "Output is a bare filename inside output/ (default: <input stem>"
            "_fade.mp4) and is never overwritten."
        ),
    )
    def fade(
        input: str,
        fade_in: float = 0.0,
        fade_out: float = 0.0,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        for name, value in (("fade_in", fade_in), ("fade_out", fade_out)):
            _check_finite(name, value)
            if value < 0:
                raise ToolError(f"{name} must be >= 0, got {value}")
        if fade_in == 0 and fade_out == 0:
            raise ToolError(
                "at least one of fade_in/fade_out must be greater than 0"
            )

        duration = _probe_duration(resolved)
        if duration is None:
            raise ToolError(
                f"could not determine the duration of {input!r}; "
                "fading needs a probeable media file"
            )
        if fade_in > duration:
            raise ToolError(
                f"fade_in={fade_in} is beyond the input duration "
                f"{duration:.3f}s"
            )
        if fade_out > duration:
            raise ToolError(
                f"fade_out={fade_out} is beyond the input duration "
                f"{duration:.3f}s"
            )

        video_filters: list[str] = []
        audio_filters: list[str] = []
        if fade_in > 0:
            video_filters.append(f"fade=t=in:st=0:d={fade_in:.6f}")
            audio_filters.append(f"afade=t=in:st=0:d={fade_in:.6f}")
        if fade_out > 0:
            video_filters.append(
                f"fade=t=out:st={duration - fade_out:.6f}:d={fade_out:.6f}"
            )
            audio_filters.append(
                f"afade=t=out:st={duration - fade_out:.6f}:d={fade_out:.6f}"
            )

        summary = _probe_summary(resolved)
        has_audio = bool(summary["audio"])

        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "fade")
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-vf", ",".join(video_filters),
            "-map", "0:v:0", "-map", "0:a:0?",
        ]
        if has_audio:
            argv += ["-af", ",".join(audio_filters), *_AUDIO_ARGS]
        argv += [
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p", *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        return _render_result(resolved, out_path, tool="fade")

    @server.tool(
        name="scale_video",
        title="Scale video",
        description=(
            "Resize an input video and render into output/. Provide 'width' "
            "and/or 'height' in pixels (integers >= 2); when only one is "
            "given the other is computed to preserve the aspect ratio (forced "
            "even for yuv420p). The video is re-encoded (libx264 CRF 18 + "
            "AAC 192k) and any audio stream is preserved. Inputs must live "
            "under input/footage/ or input/resources/<category>/. Output is a "
            "bare filename inside output/ (default: <input stem>_scaled.mp4) "
            "and is never overwritten."
        ),
    )
    def scale_video(
        input: str,
        width: float | None = None,
        height: float | None = None,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        if width is None and height is None:
            raise ToolError("provide at least one of width or height")
        scaled_width = _as_dimension("width", width)
        scaled_height = _as_dimension("height", height)

        scale = _scale_filter(scaled_width, scaled_height)

        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "scaled")
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-vf", scale,
            "-map", "0:v:0", "-map", "0:a:0?",
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
            *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        return _render_result(resolved, out_path, tool="scale_video")

    @server.tool(
        name="crop_video",
        title="Crop video",
        description=(
            "Crop a rectangular region out of an input video and render into "
            "output/. 'x'/'y' locate the crop box's top-left corner in "
            "pixels (integers >= 0); 'width'/'height' are the crop size "
            "(integers >= 2) and must fit inside the source frame. Optionally "
            "rescale the cropped result via 'scale_width' and/or "
            "'scale_height' (the missing dimension preserves the cropped "
            "aspect ratio, forced even). The video is re-encoded (libx264 "
            "CRF 18 + AAC 192k) and any audio stream is preserved. Inputs "
            "must live under input/footage/ or input/resources/<category>/. "
            "Output is a bare filename inside output/ (default: <input "
            "stem>_cropped.mp4) and is never overwritten."
        ),
    )
    def crop_video(
        input: str,
        x: float,
        y: float,
        width: float,
        height: float,
        scale_width: float | None = None,
        scale_height: float | None = None,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        crop_x = _as_offset("x", x)
        crop_y = _as_offset("y", y)
        crop_width = _as_dimension("width", width)
        crop_height = _as_dimension("height", height)
        if crop_width is None or crop_height is None:
            raise ToolError("width and height are required for crop_video")

        summary = _probe_summary(resolved)
        video = summary.get("video") or []
        if not video:
            raise ToolError(f"{input!r} has no video stream to crop")
        src_width = video[0].get("width")
        src_height = video[0].get("height")
        if not src_width or not src_height:
            raise ToolError(f"could not determine the frame size of {input!r}")
        if crop_x + crop_width > src_width or crop_y + crop_height > src_height:
            raise ToolError(
                f"crop box {crop_width}x{crop_height}+{crop_x}+{crop_y} does "
                f"not fit in the {src_width}x{src_height} source frame"
            )

        filters = [f"crop={crop_width}:{crop_height}:{crop_x}:{crop_y}"]
        scaled_width = _as_dimension("scale_width", scale_width)
        scaled_height = _as_dimension("scale_height", scale_height)
        if scaled_width is not None or scaled_height is not None:
            filters.append(_scale_filter(scaled_width, scaled_height))

        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "cropped")
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-vf", ",".join(filters),
            "-map", "0:v:0", "-map", "0:a:0?",
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
            *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        result = _render_result(resolved, out_path, tool="crop_video")
        result["crop"] = {
            "x": crop_x, "y": crop_y,
            "width": crop_width, "height": crop_height,
        }
        return result

    @server.tool(
        name="apply_blur",
        title="Blur video",
        description=(
            "Blur an input video with a Gaussian blur (FFmpeg gblur) and "
            "render into output/. 'sigma' is the blur strength in pixels "
            "(must be > 0 and <= 100; default 5.0, pass null for the "
            "default). The video is re-encoded (libx264 CRF 18 + AAC 192k) "
            "and any audio stream is preserved. Inputs must live under "
            "input/footage/ or input/resources/<category>/. Output is a bare "
            "filename inside output/ (default: <input stem>_blurred.mp4) and "
            "is never overwritten."
        ),
    )
    def apply_blur(
        input: str,
        sigma: float | None = None,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        if sigma is None:
            strength = 5.0
        else:
            strength = _check_blur_sigma("sigma", sigma)

        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "blurred")
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-vf", f"gblur=sigma={strength}",
            "-map", "0:v:0", "-map", "0:a:0?",
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
            *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        result = _render_result(resolved, out_path, tool="apply_blur")
        result["sigma"] = strength
        return result

    @server.tool(
        name="apply_sharpen",
        title="Sharpen video",
        description=(
            "Sharpen an input video with an unsharp mask (FFmpeg unsharp) and "
            "render into output/. 'amount' is the sharpen strength (must be "
            "> 0 and <= 5; default 1.0, pass null for the default). Uses a "
            "fixed 5x5 luma kernel, so colors are not sharpened. The video is "
            "re-encoded (libx264 CRF 18 + AAC 192k) and any audio stream is "
            "preserved. Inputs must live under input/footage/ or "
            "input/resources/<category>/. Output is a bare filename inside "
            "output/ (default: <input stem>_sharpened.mp4) and is never "
            "overwritten."
        ),
    )
    def apply_sharpen(
        input: str,
        amount: float | None = None,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        if amount is None:
            strength = 1.0
        else:
            strength = _check_sharpen_amount("amount", amount)

        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "sharpened")
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-vf", f"unsharp=luma_msize_x=5:luma_msize_y=5:luma_amount={strength}",
            "-map", "0:v:0", "-map", "0:a:0?",
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
            *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        result = _render_result(resolved, out_path, tool="apply_sharpen")
        result["amount"] = strength
        return result

    @server.tool(
        name="combine_effects",
        title="Combine multiple effects",
        description=(
            "Apply SEVERAL effects to ONE input video in a single render. "
            "'effects' is an ordered list of effect objects, applied in the "
            "order given and joined into one FFmpeg filtergraph. Each object "
            "needs a 'type' key. Supported types: "
            "color (brightness [-1,1], contrast [0,2], saturation [0,3]); "
            "fade (fade_in/fade_out seconds, at least one > 0); "
            "scale (width and/or height px; the missing dimension preserves "
            "aspect ratio); "
            "volume (multiplier >= 0, audio only); "
            "blur (sigma in pixels, > 0 and <= 100, default 5); "
            "sharpen (amount > 0 and <= 5, default 1). The result is "
            "re-encoded once (libx264 CRF 18 + AAC 192k) with any audio "
            "preserved. Inputs must live under input/footage/ or "
            "input/resources/<category>/. "
            "Output is a bare filename inside output/ (default: <input stem>"
            "_combined.mp4) and is never overwritten."
        ),
    )
    def combine_effects(
        input: str,
        effects: list[dict[str, Any]],
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        if not isinstance(effects, list):
            raise ToolError("effects must be a list of effect objects")
        if not effects:
            raise ToolError("effects must contain at least one effect object")

        summary = _probe_summary(resolved)
        has_audio = bool(summary["audio"])
        duration = summary["format"].get("duration_seconds")

        video_filters: list[str] = []
        audio_filters: list[str] = []
        applied: list[str] = []

        for index, spec in enumerate(effects):
            if not isinstance(spec, dict):
                raise ToolError(
                    f"effects[{index}] must be an object with a 'type' key, "
                    f"got {spec!r}"
                )
            kind = spec.get("type")
            if not isinstance(kind, str) or not kind.strip():
                raise ToolError(
                    f"effects[{index}] is missing a non-empty 'type' string"
                )
            kind = kind.strip().lower()

            if kind == "color":
                video_filters.append(_build_color_filter(spec))
            elif kind == "scale":
                video_filters.append(_build_scale_filter(spec))
            elif kind == "volume":
                if not has_audio:
                    raise ToolError(
                        f"effects[{index}] (volume) needs an audio stream, but "
                        f"{input!r} has none"
                    )
                audio_filters.append(_build_volume_filter(spec))
            elif kind == "blur":
                video_filters.append(_build_blur_filter(spec))
            elif kind == "sharpen":
                video_filters.append(_build_sharpen_filter(spec))
            elif kind == "fade":
                fade_in = float(spec.get("fade_in", 0.0))
                fade_out = float(spec.get("fade_out", 0.0))
                for name, value in (("fade_in", fade_in), ("fade_out", fade_out)):
                    _check_finite(name, value)
                    if value < 0:
                        raise ToolError(f"{name} must be >= 0, got {value}")
                if fade_in == 0 and fade_out == 0:
                    raise ToolError(
                        f"effects[{index}] (fade): at least one of fade_in/"
                        "fade_out must be greater than 0"
                    )
                if duration is None:
                    raise ToolError(
                        f"effects[{index}] (fade) needs a probeable duration"
                    )
                if fade_in > duration or fade_out > duration:
                    raise ToolError(
                        f"effects[{index}] (fade): durations exceed the input "
                        f"duration {duration:.3f}s"
                    )
                if fade_in > 0:
                    video_filters.append(f"fade=t=in:st=0:d={fade_in:.6f}")
                    if has_audio:
                        audio_filters.append(
                            f"afade=t=in:st=0:d={fade_in:.6f}"
                        )
                if fade_out > 0:
                    video_filters.append(
                        f"fade=t=out:st={duration - fade_out:.6f}:"
                        f"d={fade_out:.6f}"
                    )
                    if has_audio:
                        audio_filters.append(
                            f"afade=t=out:st={duration - fade_out:.6f}:"
                            f"d={fade_out:.6f}"
                        )
            else:
                raise ToolError(
                    f"effects[{index}] has unknown type {kind!r}; supported "
                    "types: " + ", ".join(_EFFECT_TYPES)
                )
            applied.append(kind)

        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "combined")
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
        ]
        if video_filters:
            argv += ["-vf", ",".join(video_filters)]
        argv += ["-map", "0:v:0", "-map", "0:a:0?"]
        if video_filters:
            argv += [* _VIDEO_ARGS, "-pix_fmt", "yuv420p"]
        else:
            argv += ["-c:v", "copy"]
        if audio_filters:
            argv += ["-af", ",".join(audio_filters), *_AUDIO_ARGS]
        argv += [* _FASTSTART, str(out_path)]
        _run_ffmpeg_or_raise(argv)
        result = _render_result(resolved, out_path, tool="combine_effects")
        result["effects_applied"] = applied
        return result
