"""Effect tools (M4+): extract_thumbnail, preview_frames, apply_color,
set_volume, fade, scale_video, crop_video, apply_blur, apply_sharpen,
set_speed, rotate_video, flip_video, letterbox_video, apply_vignette,
apply_color_temperature, normalize_loudness, add_echo, apply_film_grain,
apply_tint, apply_gamma, apply_pixelate, reverse_video, blur_region,
apply_hue, deinterlace, combine_effects.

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
    ``apply_sharpen`` (``unsharp`` filter), ``set_speed``
    (``setpts``/``atempo``), ``rotate_video`` (``transpose``),
    ``flip_video`` (``hflip``/``vflip``), ``letterbox_video`` (``pad``),
    ``apply_vignette`` (``vignette``), ``apply_color_temperature``
    (``colortemperature``), ``apply_film_grain`` (``noise``),
    ``apply_tint`` (``colorize``), ``apply_gamma`` (``gamma``) and
    ``apply_pixelate`` (``scale`` down and back up with the neighbor
    resampler) re-encode video through an FFmpeg filtergraph
    (libx264 CRF 18 + AAC 192k, ``-pix_fmt yuv420p`` for encoder safety)
    while preserving any audio stream;
  * ``reverse_video`` (``reverse`` filter, plus ``areverse`` when an audio
    stream is present) re-encodes the clip in one pass — FFmpeg keeps the
    entire clip in memory, so prefer it for shorter inputs;
 * ``crop_video`` (``crop`` filter plus an optional ``scale`` rescale) joins
   the re-encoding family; the crop box is validated against the probed frame
   size before rendering;
 * ``blur_region`` crops a fixed rectangle, blurs (``gblur``) or pixelates
   (``scale`` down and back up) just that region, and overlays it back onto
   the untouched frame; the region box is validated against the probed frame
   size before rendering;
 * ``apply_hue`` (``hue`` filter) and ``deinterlace`` (``yadif`` filter)
   join the re-encoding family (``hue`` like ``apply_blur`` without probing,
   ``yadif`` after requiring a video stream);
 * ``set_volume`` stream-copies the video (``-c:v copy``) and re-encodes only
   the audio (``volume`` filter + AAC), so a volume change never degrades the
   picture;
 * ``normalize_loudness`` (``loudnorm`` filter) and ``add_echo``
   (``aecho`` filter) are audio-only: the video stream is stream-copied
   (``-c:v copy``) and only the audio is re-encoded (AAC 192k).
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
    _SOUND_FROM_START,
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
    "color", "fade", "scale", "volume", "blur", "sharpen",
    "speed", "rotate", "flip", "letterbox", "vignette",
    "colortemperature", "loudnorm", "echo", "grain", "tint", "gamma",
    "pixelate", "reverse", "hue", "deinterlace",
)

# Aliased spec types: alternative spellings that map onto a canonical
# combine_effects type so clients can use either form (e.g. the standalone
# tool is ``apply_color_temperature``, so accept ``color_temperature`` as an
# alias for the canonical ``colortemperature`` spec type).
_EFFECT_ALIASES: dict[str, str] = {
    "color_temperature": "colortemperature",
}

# Named combine_effects presets: pure-data effect lists expanded (in order)
# before validation, ahead of any explicit ``effects`` entries, so explicit
# effects append after the preset base. Each preset is built only from the
# effect types above, so a preset is just shorthand for an explicit list.
_COMBINE_PRESETS: dict[str, list[dict[str, Any]]] = {
    "cinematic": [
        {"type": "colortemperature", "temperature": 5600},
        {"type": "color", "contrast": 1.15, "saturation": 0.9},
        {"type": "vignette"},
    ],
    "social": [
        {"type": "color", "brightness": 0.05, "contrast": 1.1, "saturation": 1.2},
        {"type": "sharpen", "amount": 1.5},
    ],
    "vhs": [
        {"type": "color", "saturation": 0.85, "contrast": 1.1},
        {"type": "hue", "saturation": 0.9},
        {"type": "grain", "strength": 20},
    ],
    "bw": [
        {"type": "color", "saturation": 0.0},
    ],
}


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


def _fmt_sigma(sigma: float) -> str:
    """Render a ``gblur`` sigma without a trailing ``.0`` (``6.0`` -> ``6``)."""
    return str(int(sigma)) if sigma == int(sigma) else repr(sigma)


def _build_blur_filter(spec: dict[str, Any]) -> str:
    sigma = _check_blur_sigma("blur.sigma", spec.get("sigma", 5.0))
    return f"gblur=sigma={_fmt_sigma(sigma)}"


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


# Speed factor: 0.1 (ten times slower) to 10 (ten times faster). atempo only
# accepts [0.5, 2.0], so factors outside that window are decomposed into a
# chain of atempo stages; the video timing uses setpts=PTS/factor.
_SPEED_FACTOR_MIN = 0.1
_SPEED_FACTOR_MAX = 10.0


def _check_speed_factor(name: str, value: Any) -> float:
    try:
        factor = float(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be a number, got {value!r}") from None
    _check_finite(name, factor)
    if not _SPEED_FACTOR_MIN <= factor <= _SPEED_FACTOR_MAX:
        raise ToolError(f"{name} must be between 0.1 and 10, got {value}")
    return factor


def _whole_sound(duration: float | None) -> str:
    """Filters that make the sound last as long as the file, for reversing.

    Sound that stops before the picture would otherwise start too early.
    """
    pad = f",apad=whole_dur={duration:.6f}" if duration else ""
    return _SOUND_FROM_START + pad


def _atempo_chain(factor: float) -> list[str]:
    """Decompose *factor* into atempo stages, each within [0.5, 2.0]
    (atempo's range); an identity remainder is dropped."""
    stages: list[float] = []
    remaining = factor
    while remaining > 2.0:
        stages.append(2.0)
        remaining /= 2.0
    while remaining < 0.5:
        stages.append(0.5)
        remaining /= 0.5
    if not math.isclose(remaining, 1.0):
        stages.append(remaining)
    return [f"atempo={stage:g}" for stage in stages]


def _check_rotate_angle(name: str, value: Any) -> int:
    if isinstance(value, bool):
        raise ToolError(f"{name} must be one of 90, 180, 270, got {value!r}")
    try:
        angle = int(value)
    except (TypeError, ValueError):
        raise ToolError(
            f"{name} must be one of 90, 180, 270, got {value!r}"
        ) from None
    if angle != value or angle not in (90, 180, 270):
        raise ToolError(f"{name} must be one of 90, 180, 270, got {value!r}")
    return angle


def _rotate_filters(angle: int) -> list[str]:
    """transpose filters for a right-angle rotation: 90 and 270 swap width
    and height; 180 is two consecutive 90-degree turns."""
    if angle == 90:
        return ["transpose=1"]
    if angle == 270:
        return ["transpose=3"]
    return ["transpose=2", "transpose=2"]


def _check_flip_flag(name: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ToolError(f"{name} must be a boolean, got {value!r}")
    return value


def _flip_filters(horizontal: bool, vertical: bool) -> list[str]:
    if not horizontal and not vertical:
        raise ToolError(
            "flip effect needs at least one of horizontal or vertical"
        )
    filters: list[str] = []
    if horizontal:
        filters.append("hflip")
    if vertical:
        filters.append("vflip")
    return filters


def _letterbox_targets(
    width: int | None,
    height: int | None,
    src_width: int,
    src_height: int,
) -> tuple[int, int]:
    """Resolve the target frame: the missing dimension follows the source
    aspect ratio, both dimensions are forced even for yuv420p, and the frame
    must be at least the source size in every dimension (letterbox only adds
    black bars, it never crops)."""
    if width is None:
        width = round(height * src_width / src_height)
    elif height is None:
        height = round(width * src_height / src_width)
    frame_width = max(2, width // 2 * 2)
    frame_height = max(2, height // 2 * 2)
    if frame_width < src_width or frame_height < src_height:
        raise ToolError(
            f"letterbox only adds black bars: target {frame_width}x"
            f"{frame_height} is smaller than the source {src_width}x"
            f"{src_height}"
        )
    return frame_width, frame_height


def _letterbox_frame(
    width: int | None,
    height: int | None,
    summary: dict[str, Any],
) -> tuple[int, int]:
    if width is None and height is None:
        raise ToolError("letterbox needs at least one of width or height")
    if not summary["video"]:
        raise ToolError(
            "letterbox needs a video stream to compute the target frame"
        )
    return _letterbox_targets(
        width,
        height,
        int(summary["video"][0]["width"]),
        int(summary["video"][0]["height"]),
    )


def _build_letterbox_filter(
    spec: dict[str, Any], summary: dict[str, Any]
) -> str:
    width = _as_dimension("letterbox.width", spec.get("width"))
    height = _as_dimension("letterbox.height", spec.get("height"))
    frame_width, frame_height = _letterbox_frame(width, height, summary)
    return (
        f"pad={frame_width}:{frame_height}:"
        f"(ow-iw)/2:(oh-ih)/2:color=black"
    )


def _check_vignette_angle(name: str, value: Any) -> float:
    try:
        angle = float(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be a number, got {value!r}") from None
    _check_finite(name, angle)
    if not 0 < angle <= math.pi:
        raise ToolError(
            f"{name} must be a positive angle in radians up to pi, got "
            f"{value}"
        )
    return angle


def _build_vignette_filter(spec: dict[str, Any]) -> str:
    angle = _check_vignette_angle(
        "vignette.angle", spec.get("angle", math.pi / 5)
    )
    return f"vignette=angle={angle}"


_TEMPERATURE_MIN = 1000.0
_TEMPERATURE_MAX = 40000.0


def _check_temperature(name: str, value: Any) -> float:
    try:
        kelvin = float(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be a number, got {value!r}") from None
    _check_finite(name, kelvin)
    if not _TEMPERATURE_MIN <= kelvin <= _TEMPERATURE_MAX:
        raise ToolError(
            f"{name} must be between 1000 and 40000 kelvin, got {value}"
        )
    return kelvin


def _build_temperature_filter(spec: dict[str, Any]) -> str:
    kelvin = _check_temperature(
        "colortemperature.temperature", spec.get("temperature", 6500.0)
    )
    return f"colortemperature=temperature={kelvin:g}"


def _check_echo_delay(name: str, value: Any) -> int:
    if isinstance(value, bool):
        raise ToolError(f"{name} must be an integer, got {value!r}")
    try:
        delay = int(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be an integer, got {value!r}") from None
    if delay != value or not 1 <= delay <= 10000:
        raise ToolError(
            f"{name} must be between 1 and 10000 ms, got {value!r}"
        )
    return delay


def _check_echo_decay(name: str, value: Any) -> float:
    try:
        decay = float(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be a number, got {value!r}") from None
    _check_finite(name, decay)
    if not 0 < decay <= 1:
        raise ToolError(f"{name} must be > 0 and <= 1, got {value!r}")
    return decay


def _build_echo_filter(spec: dict[str, Any]) -> str:
    in_delay = _check_echo_delay(
        "echo.in_delay_ms", spec.get("in_delay_ms", 800)
    )
    decay = _check_echo_decay("echo.decay", spec.get("decay", 0.88))
    out_delay = _check_echo_delay(
        "echo.out_delay_ms", spec.get("out_delay_ms", 60)
    )
    out_decay = _check_echo_decay("echo.out_decay", spec.get("out_decay", 0.4))
    return (
        f"aecho=delays='{in_delay},{out_delay}'"
        f":decays='{decay:g},{out_decay:g}'"
    )


# noise alls (film grain strength): 1-100; temporal mode (allf=t) re-rolls
# the grain every frame, allf=u keeps a static grain across frames.
_GRAIN_MIN = 1.0
_GRAIN_MAX = 100.0


def _check_grain_strength(name: str, value: Any) -> float:
    try:
        strength = float(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be a number, got {value!r}") from None
    _check_finite(name, strength)
    if not _GRAIN_MIN <= strength <= _GRAIN_MAX:
        raise ToolError(
            f"{name} must be between {_GRAIN_MIN:g} and {_GRAIN_MAX:g}, "
            f"got {value}"
        )
    return strength


def _check_grain_temporal(name: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ToolError(f"{name} must be a boolean, got {value!r}")
    return value


def _build_grain_filter(spec: dict[str, Any]) -> str:
    strength = _check_grain_strength(
        "grain.strength", spec.get("strength", 10.0)
    )
    temporal = _check_grain_temporal(
        "grain.temporal", spec.get("temporal", True)
    )
    return f"noise=alls={strength:g}:allf={'t' if temporal else 'u'}"


# colorize: hue in 0-360 degrees, saturation and lightness in 0-1.
_TINT_HUE_MAX = 360.0


def _check_tint_hue(name: str, value: Any) -> float:
    try:
        hue = float(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be a number, got {value!r}") from None
    _check_finite(name, hue)
    if not 0 <= hue <= _TINT_HUE_MAX:
        raise ToolError(
            f"{name} must be between 0 and {_TINT_HUE_MAX:g} degrees, "
            f"got {value}"
        )
    return hue


def _check_tint_unit(name: str, value: Any) -> float:
    try:
        unit = float(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be a number, got {value!r}") from None
    _check_finite(name, unit)
    if not 0 <= unit <= 1:
        raise ToolError(f"{name} must be between 0 and 1, got {value}")
    return unit


def _build_tint_filter(spec: dict[str, Any]) -> str:
    hue = _check_tint_hue("tint.hue", spec.get("hue", 20.0))
    saturation = _check_tint_unit(
        "tint.saturation", spec.get("saturation", 1.0)
    )
    lightness = _check_tint_unit(
        "tint.lightness", spec.get("lightness", 0.5)
    )
    return (
        f"colorize=hue={hue:g}:saturation={saturation:g}:"
        f"lightness={lightness:g}"
    )


# gamma: per-channel gamma in 0.1-9.99 (the gamma filter's native range);
# below 1 brightens midtones, above 1 darkens them. The pinned FFmpeg build
# has no `gamma` filter, so this is implemented with `lutyuv` expression
# lookups: each channel maps to the matching plane in order (red→y,
# green→u, blue→v) with out = in^g. In `lutyuv` expressions `val` is the
# 0-255 plane value, so the expression normalizes it (`val/255`), raises it
# to the channel gamma, and scales back to 0-255 (`255*pow(val/255,g)`).
_GAMMA_MIN = 0.1
_GAMMA_MAX = 9.99


def _check_gamma(name: str, value: Any) -> float:
    try:
        gamma = float(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be a number, got {value!r}") from None
    _check_finite(name, gamma)
    if not _GAMMA_MIN <= gamma <= _GAMMA_MAX:
        raise ToolError(
            f"{name} must be between {_GAMMA_MIN:g} and {_GAMMA_MAX:g}, "
            f"got {value}"
        )
    return gamma


def _build_gamma_filter(spec: dict[str, Any]) -> str:
    base = _check_gamma("gamma.gamma", spec.get("gamma", 1.0))
    red = _check_gamma("gamma.red", spec.get("red", base))
    green = _check_gamma("gamma.green", spec.get("green", base))
    blue = _check_gamma("gamma.blue", spec.get("blue", base))
    expr = lambda g: f"255*pow(val/255,{g:g})"  # noqa: E731
    return (
        f"lutyuv=y='{expr(red)}':u='{expr(green)}':v='{expr(blue)}'"
    )


# pixelate: downscale by an integer factor and upscale back with the
# neighbor sampler. The factor bounds keep the intermediate frame at a
# reasonable size (2 for subtle blocks, 64 for strong abstraction).
_PIXELATE_MIN = 2
_PIXELATE_MAX = 64


def _check_pixelate_factor(name: str, value: Any) -> int:
    if isinstance(value, bool):
        raise ToolError(f"{name} must be an integer, got {value!r}")
    try:
        factor = int(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be an integer, got {value!r}") from None
    if factor != value or not _PIXELATE_MIN <= factor <= _PIXELATE_MAX:
        raise ToolError(
            f"{name} must be an integer between {_PIXELATE_MIN} and "
            f"{_PIXELATE_MAX}, got {value!r}"
        )
    return factor


def _build_pixelate_filter(
    spec: dict[str, Any], summary: dict[str, Any]
) -> str:
    if not summary["video"]:
        raise ToolError(
            "pixelate needs a video stream to compute the block size"
        )
    factor = _check_pixelate_factor(
        "pixelate.factor", spec.get("factor", 16)
    )
    stream = summary["video"][0]
    width = max(2, int(stream["width"]) // factor)
    height = max(2, int(stream["height"]) // factor)
    return (
        f"scale={width}:{height}:flags=neighbor,"
        f"scale={int(stream['width'])}:{int(stream['height'])}:"
        f"flags=neighbor"
    )


# hue filter ranges (FFmpeg docs): angle in degrees, -360..360; saturation
# and brightness are -1..1 multipliers/offsets around neutral (1 and 0).
_HUE_ANGLE_MIN = -360.0
_HUE_ANGLE_MAX = 360.0
_HUE_SCALE_MIN = -1.0
_HUE_SCALE_MAX = 1.0


def _check_hue_value(name: str, value: Any, lo: float, hi: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be a number, got {value!r}") from None
    _check_finite(name, number)
    if not lo <= number <= hi:
        raise ToolError(f"{name} must be between {lo} and {hi}, got {value!r}")
    return number


def _build_hue_filter(spec: dict[str, Any]) -> str:
    angle = _check_hue_value(
        "hue.hue", spec.get("hue", 0.0), _HUE_ANGLE_MIN, _HUE_ANGLE_MAX
    )
    saturation = _check_hue_value(
        "hue.saturation", spec.get("saturation", 1.0),
        _HUE_SCALE_MIN, _HUE_SCALE_MAX,
    )
    brightness = _check_hue_value(
        "hue.brightness", spec.get("brightness", 0.0),
        _HUE_SCALE_MIN, _HUE_SCALE_MAX,
    )
    return f"hue=h={angle:g}:s={saturation:g}:b={brightness:g}"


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
            "input/resources/<category>/, or output/ (earlier renders chain in). Output is a bare filename inside "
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
            "input/footage/ or input/resources/<category>/, or output/ (earlier renders chain in). Output is a "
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
            "input/footage/ or input/resources/<category>/, or output/ (earlier renders chain in). Output is a bare "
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
            "input/resources/<category>/, or output/ (earlier renders chain in). Output is a bare filename inside "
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
            "live under input/footage/ or input/resources/<category>/, or output/ (earlier renders chain in). "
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
            "even for yuv420p). Optionally pass 'fps' (a number > 0) to also "
            "set the output frame rate; the source frame rate is preserved "
            "when it is not given. The video is re-encoded (libx264 CRF 18 + "
            "AAC 192k) and any audio stream is preserved. Inputs must live "
            "under input/footage/ or input/resources/<category>/, or output/ (earlier renders chain in). Output is a "
            "bare filename inside output/ (default: <input stem>_scaled.mp4) "
            "and is never overwritten."
        ),
    )
    def scale_video(
        input: str,
        width: float | None = None,
        height: float | None = None,
        fps: float | None = None,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        if width is None and height is None:
            raise ToolError("provide at least one of width or height")
        scaled_width = _as_dimension("width", width)
        scaled_height = _as_dimension("height", height)
        if fps is not None:
            if (
                isinstance(fps, bool)
                or not isinstance(fps, (int, float))
                or not math.isfinite(fps)
                or fps <= 0
            ):
                raise ToolError(f"fps must be > 0, got {fps!r}")

        scale = _scale_filter(scaled_width, scaled_height)
        if fps is not None:
            scale = f"{scale},fps={fps:g}"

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
            "must live under input/footage/ or input/resources/<category>/, or output/ (earlier renders chain in). "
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
            "input/footage/ or input/resources/<category>/, or output/ (earlier renders chain in). Output is a bare "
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
            "-vf", f"gblur=sigma={_fmt_sigma(strength)}",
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
            "input/resources/<category>/, or output/ (earlier renders chain in). Output is a bare filename inside "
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
        name="set_speed",
        title="Change playback speed",
        description=(
            "Change the playback speed of an input video and render into "
            "output/. 'factor' is the speed multiplier: 1.0 keeps the "
            "duration, 2.0 is twice as fast, 0.5 is twice as slow (must be "
            "between 0.1 and 10). Video timing uses setpts=PTS/factor; the "
            "audio uses a chain of atempo stages (each within [0.5, 2.0]). "
            "The video is re-encoded (libx264 CRF 18 + AAC 192k) and any "
            "audio stream is preserved; the output duration is roughly the "
            "input duration divided by the factor. Inputs must live under "
            "input/footage/ or input/resources/<category>/, or output/ (earlier renders chain in). Output is a "
            "bare filename inside output/ (default: <input stem>_speed.mp4) "
            "and is never overwritten."
        ),
    )
    def set_speed(
        input: str,
        factor: float,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        speed = _check_speed_factor("factor", factor)
        summary = _probe_summary(resolved)
        has_audio = bool(summary["audio"])
        applies = not math.isclose(speed, 1.0)

        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "speed")
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
        ]
        if applies:
            argv += ["-vf", f"setpts=PTS/{speed:g}"]
        argv += ["-map", "0:v:0", "-map", "0:a:0?"]
        if applies and has_audio:
            chain = _atempo_chain(speed)
            if chain:
                argv += ["-af", ",".join([_SOUND_FROM_START, *chain])]
        argv += [
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
            *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        result = _render_result(resolved, out_path, tool="set_speed")
        result["factor"] = speed
        return result

    @server.tool(
        name="rotate_video",
        title="Rotate video",
        description=(
            "Rotate an input video by a right angle and render into "
            "output/. 'angle' must be 90, 180 or 270 degrees; 90 and 270 "
            "swap width and height. The video is re-encoded (libx264 CRF 18 "
            "+ AAC 192k) and any audio stream is preserved. Inputs must "
            "live under input/footage/ or input/resources/<category>/, or output/ (earlier renders chain in). "
            "Output is a bare filename inside output/ (default: <input "
            "stem>_rotated.mp4) and is never overwritten."
        ),
    )
    def rotate_video(
        input: str,
        angle: int,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        rotation = _check_rotate_angle("angle", angle)

        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "rotated")
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-vf", ",".join(_rotate_filters(rotation)),
            "-map", "0:v:0", "-map", "0:a:0?",
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
            *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        result = _render_result(resolved, out_path, tool="rotate_video")
        result["angle"] = rotation
        return result

    @server.tool(
        name="flip_video",
        title="Flip video",
        description=(
            "Mirror an input video and render into output/. 'horizontal' "
            "mirrors left-to-right (FFmpeg hflip) and 'vertical' mirrors "
            "top-to-bottom (vflip); at least one must be true. The video is "
            "re-encoded (libx264 CRF 18 + AAC 192k) and any audio stream "
            "is preserved. Inputs must live under input/footage/ or "
            "input/resources/<category>/, or output/ (earlier renders chain in). Output is a bare filename inside "
            "output/ (default: <input stem>_flipped.mp4) and is never "
            "overwritten."
        ),
    )
    def flip_video(
        input: str,
        horizontal: bool = False,
        vertical: bool = False,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        filters = _flip_filters(bool(horizontal), bool(vertical))

        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "flipped")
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
        result = _render_result(resolved, out_path, tool="flip_video")
        result["horizontal"] = bool(horizontal)
        result["vertical"] = bool(vertical)
        return result

    @server.tool(
        name="letterbox_video",
        title="Letterbox video",
        description=(
            "Add black bars (letterbox or pillarbox) around an input video "
            "and render into output/. Provide 'width' and/or 'height' in "
            "pixels for the target frame (at least one; the missing "
            "dimension is derived from the source aspect ratio). Target "
            "dimensions are forced even for H.264, and the target must be "
            "at least as large as the source in every dimension — "
            "letterbox only adds black bars, it never crops. The video is "
            "re-encoded (libx264 CRF 18 + AAC 192k) and any audio stream "
            "is preserved. Inputs must live under input/footage/ or "
            "input/resources/<category>/, or output/ (earlier renders chain in). Output is a bare filename inside "
            "output/ (default: <input stem>_letterboxed.mp4) and is never "
            "overwritten."
        ),
    )
    def letterbox_video(
        input: str,
        width: int | None = None,
        height: int | None = None,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        width_px = _as_dimension("width", width)
        height_px = _as_dimension("height", height)
        summary = _probe_summary(resolved)
        frame_width, frame_height = _letterbox_frame(
            width_px, height_px, summary
        )

        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "letterboxed")
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-vf", (
                f"pad={frame_width}:{frame_height}:"
                f"(ow-iw)/2:(oh-ih)/2:color=black"
            ),
            "-map", "0:v:0", "-map", "0:a:0?",
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
            *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        result = _render_result(resolved, out_path, tool="letterbox_video")
        result["frame"] = {"width": frame_width, "height": frame_height}
        return result

    @server.tool(
        name="apply_vignette",
        title="Apply vignette",
        description=(
            "Darken the corners of an input video (FFmpeg vignette) and "
            "render into output/. 'angle' is the vignette angle in radians "
            "(must be > 0 and <= pi; default pi/5, pass null for the "
            "default). The video is re-encoded (libx264 CRF 18 + AAC 192k) "
            "and any audio stream is preserved. Inputs must live under "
            "input/footage/ or input/resources/<category>/, or output/ (earlier renders chain in). Output is a "
            "bare filename inside output/ (default: <input "
            "stem>_vignette.mp4) and is never overwritten."
        ),
    )
    def apply_vignette(
        input: str,
        angle: float | None = None,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        if angle is None:
            strength = math.pi / 5
        else:
            strength = _check_vignette_angle("angle", angle)

        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "vignette")
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-vf", f"vignette=angle={strength}",
            "-map", "0:v:0", "-map", "0:a:0?",
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
            *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        result = _render_result(resolved, out_path, tool="apply_vignette")
        result["angle"] = strength
        return result

    @server.tool(
        name="apply_color_temperature",
        title="Adjust color temperature",
        description=(
            "Shift the color temperature of an input video (FFmpeg "
            "colortemperature) and render into output/. 'temperature' is "
            "the target color temperature in kelvin (must be between 1000 "
            "and 40000; default 6500 is roughly neutral — lower values "
            "warm the image, higher values cool it; pass null for the "
            "default). The video is re-encoded (libx264 CRF 18 + AAC 192k) "
            "and any audio stream is preserved. Inputs must live under "
            "input/footage/ or input/resources/<category>/, or output/ (earlier renders chain in). Output is a "
            "bare filename inside output/ (default: <input "
            "stem>_color_temp.mp4) and is never overwritten."
        ),
    )
    def apply_color_temperature(
        input: str,
        temperature: float | None = None,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        if temperature is None:
            kelvin = 6500.0
        else:
            kelvin = _check_temperature("temperature", temperature)

        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "color_temp")
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-vf", f"colortemperature=temperature={kelvin:g}",
            "-map", "0:v:0", "-map", "0:a:0?",
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
            *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        result = _render_result(
            resolved, out_path, tool="apply_color_temperature"
        )
        result["temperature"] = kelvin
        return result

    @server.tool(
        name="normalize_loudness",
        title="Normalize loudness",
        description=(
            "Normalize the loudness of an input video's audio (FFmpeg "
            "loudnorm) and render into output/. The video stream is "
            "stream-copied (-c:v copy) and only the audio is re-encoded "
            "(AAC 192k); the input must contain an audio stream. Inputs "
            "must live under input/footage/ or "
            "input/resources/<category>/, or output/ (earlier renders chain in). Output is a bare filename inside "
            "output/ (default: <input stem>_loudnorm.mp4) and is never "
            "overwritten."
        ),
    )
    def normalize_loudness(
        input: str,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        summary = _probe_summary(resolved)
        if not summary["audio"]:
            raise ToolError(
                f"{input!r} has no audio stream; normalize_loudness needs "
                "an audio track"
            )

        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "loudnorm")
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-map", "0:v:0", "-map", "0:a:0",
            "-c:v", "copy",
            "-af", "loudnorm",
            *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        return _render_result(resolved, out_path, tool="normalize_loudness")

    @server.tool(
        name="add_echo",
        title="Add echo",
        description=(
            "Add an echo to an input video's audio (FFmpeg aecho) and "
            "render into output/. 'in_delay_ms' (default 800) and "
            "'out_delay_ms' (default 60) are the echo delays in ms (1-"
            "10000); 'decay' (default 0.88) and 'out_decay' (default 0.4) "
            "are the reflection intensities (must be > 0 and <= 1). The "
            "video stream is stream-copied (-c:v copy) and only the audio "
            "is re-encoded (AAC 192k); the input must contain an audio "
            "stream. Inputs must live under input/footage/ or "
            "input/resources/<category>/, or output/ (earlier renders chain in). Output is a bare filename inside "
            "output/ (default: <input stem>_echo.mp4) and is never "
            "overwritten."
        ),
    )
    def add_echo(
        input: str,
        in_delay_ms: int = 800,
        decay: float = 0.88,
        out_delay_ms: int = 60,
        out_decay: float = 0.4,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        in_delay = _check_echo_delay("in_delay_ms", in_delay_ms)
        decay_value = _check_echo_decay("decay", decay)
        out_delay = _check_echo_delay("out_delay_ms", out_delay_ms)
        out_decay_value = _check_echo_decay("out_decay", out_decay)
        summary = _probe_summary(resolved)
        if not summary["audio"]:
            raise ToolError(
                f"{input!r} has no audio stream; add_echo needs an audio "
                "track"
            )

        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "echo")
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-map", "0:v:0", "-map", "0:a:0",
            "-c:v", "copy",
            "-af", (
                f"aecho=delays='{in_delay},{out_delay}'"
                f":decays='{decay_value:g},{out_decay_value:g}'"
            ),
            *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        result = _render_result(resolved, out_path, tool="add_echo")
        result.update(
            in_delay_ms=in_delay,
            decay=decay_value,
            out_delay_ms=out_delay,
            out_decay=out_decay_value,
        )
        return result

    @server.tool(
        name="apply_film_grain",
        title="Apply film grain",
        description=(
            "Add analog-style film grain to an input video (FFmpeg noise) "
            "and render into output/. 'strength' is the grain level in "
            "1-100 (default 10); 'temporal' (default true) re-rolls the "
            "grain on every frame — set it false for a static grain that "
            "holds across frames. The video is re-encoded (libx264 CRF 18 "
            "+ AAC 192k) and any audio stream is preserved. Inputs must "
            "live under input/footage/ or input/resources/<category>/, or output/ (earlier renders chain in). "
            "Output is a bare filename inside output/ (default: <input "
            "stem>_grain.mp4) and is never overwritten."
        ),
    )
    def apply_film_grain(
        input: str,
        strength: float | None = None,
        temporal: bool = True,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        grain = (
            10.0
            if strength is None
            else _check_grain_strength("strength", strength)
        )
        temporal_value = _check_grain_temporal("temporal", temporal)
        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "grain")
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-vf", _build_grain_filter(
                {"strength": grain, "temporal": temporal_value}
            ),
            "-map", "0:v:0", "-map", "0:a:0?",
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
            *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        result = _render_result(
            resolved, out_path, tool="apply_film_grain"
        )
        result.update(strength=grain, temporal=temporal_value)
        return result

    @server.tool(
        name="apply_tint",
        title="Apply a color tint",
        description=(
            "Apply a color tint to an input video (FFmpeg colorize) and "
            "render into output/. 'hue' is the tint angle in 0-360 degrees "
            "(default 20); 'saturation' (default 1) and 'lightness' "
            "(default 0.5) are in 0-1. Requires an FFmpeg build with the "
            "colorize filter (5.1 or newer). The video is re-encoded "
            "(libx264 CRF 18 + AAC 192k) and any audio stream is "
            "preserved. Inputs must live under input/footage/ or "
            "input/resources/<category>/, or output/ (earlier renders chain in). Output is a bare filename inside "
            "output/ (default: <input stem>_tinted.mp4) and is never "
            "overwritten."
        ),
    )
    def apply_tint(
        input: str,
        hue: float | None = None,
        saturation: float | None = None,
        lightness: float | None = None,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        hue_value = 20.0 if hue is None else _check_tint_hue("hue", hue)
        sat_value = (
            1.0
            if saturation is None
            else _check_tint_unit("saturation", saturation)
        )
        light_value = (
            0.5
            if lightness is None
            else _check_tint_unit("lightness", lightness)
        )
        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "tinted")
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-vf", _build_tint_filter(
                {
                    "hue": hue_value,
                    "saturation": sat_value,
                    "lightness": light_value,
                }
            ),
            "-map", "0:v:0", "-map", "0:a:0?",
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
            *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        result = _render_result(resolved, out_path, tool="apply_tint")
        result.update(
            hue=hue_value, saturation=sat_value, lightness=light_value
        )
        return result

    @server.tool(
        name="apply_gamma",
        title="Adjust gamma",
        description=(
            "Adjust the gamma of an input video (FFmpeg lutyuv expression "
            "lookups, out = in^gamma) and render into output/. 'gamma' is "
            "the per-channel gamma in 0.1-9.99 (default 1; below 1 "
            "brightens midtones, above 1 darkens them). 'red', 'green' and 'blue' (each in 0.1-9.99) override "
            "the channel value and default to 'gamma'. The video is "
            "re-encoded (libx264 CRF 18 + AAC 192k) and any audio stream "
            "is preserved. Inputs must live under input/footage/ or "
            "input/resources/<category>/, or output/ (earlier renders chain in). Output is a bare filename inside "
            "output/ (default: <input stem>_gamma.mp4) and is never "
            "overwritten."
        ),
    )
    def apply_gamma(
        input: str,
        gamma: float = 1.0,
        red: float | None = None,
        green: float | None = None,
        blue: float | None = None,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        spec = {"gamma": _check_gamma("gamma", gamma)}
        for channel, value in (
            ("red", red), ("green", green), ("blue", blue)
        ):
            if value is not None:
                spec[channel] = _check_gamma(channel, value)
        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "gamma")
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-vf", _build_gamma_filter(spec),
            "-map", "0:v:0", "-map", "0:a:0?",
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
            *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        result = _render_result(resolved, out_path, tool="apply_gamma")
        base = spec["gamma"]
        result.update(
            gamma=base,
            red=spec.get("red", base),
            green=spec.get("green", base),
            blue=spec.get("blue", base),
        )
        return result

    @server.tool(
        name="apply_pixelate",
        title="Pixelate",
        description=(
            "Pixelate an input video and render into output/. 'factor' is "
            "an integer block size in 2-64 (default 16): the video is "
            "downscaled by the factor and upscaled back with the neighbor "
            "resampler. The video is re-encoded (libx264 CRF 18 + AAC "
            "192k) and any audio stream is preserved. Inputs must live "
            "under input/footage/ or input/resources/<category>/, or output/ (earlier renders chain in). Output "
            "is a bare filename inside output/ (default: <input "
            "stem>_pixelated.mp4) and is never overwritten."
        ),
    )
    def apply_pixelate(
        input: str,
        factor: int = 16,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        factor_value = _check_pixelate_factor("factor", factor)
        summary = _probe_summary(resolved)
        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "pixelated")
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-vf", _build_pixelate_filter({"factor": factor_value}, summary),
            "-map", "0:v:0", "-map", "0:a:0?",
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
            *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        result = _render_result(resolved, out_path, tool="apply_pixelate")
        result["factor"] = factor_value
        return result

    @server.tool(
        name="blur_region",
        title="Blur region",
        description=(
            "Blur or pixelate a fixed rectangular region of an input video "
            "and render into output/. The region is cropped, blurred "
            "(FFmpeg gblur) or pixelated (scale down and back up), then "
            "overlaid back onto the untouched frame — everything outside "
            "the rectangle is left as-is. The rectangle (x, y, width, "
            "height in pixels) must fit inside the source frame; there is "
            "no automatic detection or tracking. mode 'blur' takes 'sigma' "
            "(> 0, <= 100, default 5); mode 'pixelate' takes 'factor' "
            "(integer 2-64, default 16). The video is re-encoded "
            "(libx264 CRF 18 + AAC 192k) and any audio stream is "
            "preserved. Inputs must live under input/footage/ or "
            "input/resources/<category>/, or output/ (earlier renders chain "
            "in). Output is a bare filename inside output/ (default: "
            "<input stem>_region_blurred.mp4 or "
            "<input stem>_region_pixelated.mp4) and is never overwritten."
        ),
    )
    def blur_region(
        input: str,
        x: float,
        y: float,
        width: float,
        height: float,
        mode: str = "blur",
        sigma: float | None = None,
        factor: int | None = None,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        crop_x = _as_offset("x", x)
        crop_y = _as_offset("y", y)
        crop_width = _as_dimension("width", width)
        crop_height = _as_dimension("height", height)
        mode_key = str(mode).strip().lower()
        if mode_key not in ("blur", "pixelate"):
            raise ToolError(
                f"mode must be 'blur' or 'pixelate', got {mode!r}"
            )
        if mode_key == "blur":
            strength = (
                5.0 if sigma is None else _check_blur_sigma("sigma", sigma)
            )
            region_filter = f"gblur=sigma={_fmt_sigma(strength)}"
            default_suffix = "region_blurred"
        else:
            factor_value = (
                16 if factor is None
                else _check_pixelate_factor("factor", factor)
            )
            down_width = max(2, crop_width // factor_value)
            down_height = max(2, crop_height // factor_value)
            region_filter = (
                f"scale={down_width}:{down_height}:flags=neighbor,"
                f"scale={crop_width}:{crop_height}:flags=neighbor"
            )
            default_suffix = "region_pixelated"

        summary = _probe_summary(resolved)
        if not summary["video"]:
            raise ToolError(
                f"{_rel(resolved)} has no video stream to blur"
            )
        stream = summary["video"][0]
        if crop_x + crop_width > int(stream["width"]):
            raise ToolError(
                f"region x+width ({crop_x + crop_width}) exceeds the source "
                f"width {stream['width']}"
            )
        if crop_y + crop_height > int(stream["height"]):
            raise ToolError(
                f"region y+height ({crop_y + crop_height}) exceeds the source "
                f"height {stream['height']}"
            )

        out_path = _resolve_output(
            output_name, default=_default_name(resolved, default_suffix)
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-filter_complex",
            f"[0:v]crop={crop_width}:{crop_height}:{crop_x}:{crop_y},"
            f"{region_filter}[region];"
            f"[0:v][region]overlay={crop_x}:{crop_y}[out]",
            "-map", "[out]", "-map", "0:a:0?",
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
            *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        result = _render_result(resolved, out_path, tool="blur_region")
        result["region"] = {
            "x": crop_x, "y": crop_y,
            "width": crop_width, "height": crop_height,
            "mode": mode_key,
        }
        if mode_key == "blur":
            result["sigma"] = strength
        else:
            result["factor"] = factor_value
        return result

    @server.tool(
        name="apply_hue",
        title="Apply hue shift",
        description=(
            "Shift the hue, saturation, and brightness of an input video "
            "(FFmpeg hue) and render into output/. 'hue' is the angle in "
            "degrees (-360 to 360, default 0); 'saturation' and "
            "'brightness' are -1 to 1 (defaults 1 and 0, neutral). The "
            "video is re-encoded (libx264 CRF 18 + AAC 192k) and any "
            "audio stream is preserved. Inputs must live under "
            "input/footage/ or input/resources/<category>/, or output/ "
            "(earlier renders chain in). Output is a bare filename inside "
            "output/ (default: <input stem>_hue.mp4) and is never "
            "overwritten."
        ),
    )
    def apply_hue(
        input: str,
        hue: float = 0.0,
        saturation: float = 1.0,
        brightness: float = 0.0,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        spec = {
            "hue": _check_hue_value(
                "hue", hue, _HUE_ANGLE_MIN, _HUE_ANGLE_MAX
            ),
            "saturation": _check_hue_value(
                "saturation", saturation, _HUE_SCALE_MIN, _HUE_SCALE_MAX
            ),
            "brightness": _check_hue_value(
                "brightness", brightness, _HUE_SCALE_MIN, _HUE_SCALE_MAX
            ),
        }
        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "hue")
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-vf", _build_hue_filter(spec),
            "-map", "0:v:0", "-map", "0:a:0?",
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
            *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        result = _render_result(resolved, out_path, tool="apply_hue")
        result["hue"] = spec["hue"]
        result["saturation"] = spec["saturation"]
        result["brightness"] = spec["brightness"]
        return result

    @server.tool(
        name="deinterlace",
        title="Deinterlace video",
        description=(
            "Deinterlace an input video (FFmpeg yadif, default "
            "send_frame mode) and render into output/. No parameters: "
            "yadif picks field parity automatically and deinterlaces "
            "every frame. The video is re-encoded (libx264 CRF 18 + AAC "
            "192k) and any audio stream is preserved. Inputs must live "
            "under input/footage/ or input/resources/<category>/, or "
            "output/ (earlier renders chain in). Output is a bare "
            "filename inside output/ (default: <input stem>_deinterlaced.mp4) "
            "and is never overwritten."
        ),
    )
    def deinterlace(
        input: str,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        summary = _probe_summary(resolved)
        if not summary["video"]:
            raise ToolError(
                f"{_rel(resolved)} has no video stream to deinterlace"
            )
        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "deinterlaced")
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-vf", "yadif",
            "-map", "0:v:0", "-map", "0:a:0?",
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
            *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        return _render_result(resolved, out_path, tool="deinterlace")

    @server.tool(
        name="reverse_video",
        title="Reverse video",
        description=(
            "Reverse the playback order of an input video's frames "
            "(FFmpeg reverse) and render into output/. No parameters. The "
            "audio track is reversed too (areverse) when the input has "
            "one. FFmpeg keeps the whole clip in memory, so the effect is "
            "best suited to shorter inputs. The video is re-encoded "
            "(libx264 CRF 18 + AAC 192k). Inputs must live under "
            "input/footage/ or input/resources/<category>/, or output/ (earlier renders chain in). Output is a "
            "bare filename inside output/ (default: <input "
            "stem>_reversed.mp4) and is never overwritten."
        ),
    )
    def reverse_video(
        input: str,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        summary = _probe_summary(resolved)
        has_audio = bool(summary["audio"])
        out_path = _resolve_output(
            output_name, default=_default_name(resolved, "reversed")
        )
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-vf", "reverse",
            "-map", "0:v:0", "-map", "0:a:0?",
        ]
        if has_audio:
            duration = summary["format"].get("duration_seconds")
            argv += ["-af", f"{_whole_sound(duration)},areverse"]
        argv += [
            *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
            *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        return _render_result(resolved, out_path, tool="reverse_video")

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
            "sharpen (amount > 0 and <= 5, default 1); "
            "speed (factor 0.1-10; audio uses an atempo chain); "
            "rotate (angle 90/180/270); "
            "flip (horizontal/vertical booleans, at least one true); "
            "letterbox (width and/or height px; adds black bars, never "
            "crops); "
            "vignette (angle in radians, 0 < a <= pi, default pi/5); "
            "colortemperature (kelvin 1000-40000, default 6500; "
            "'color_temperature' is accepted as an alias); "
            "loudnorm (audio only); "
            "echo (aecho delays in ms 1-10000 and decays 0-1, audio "
            "only); "
            "grain (strength 1-100, temporal true/false, default "
            "strength 10); "
            "tint (hue 0-360, saturation 0-1, lightness 0-1, defaults "
            "20/1/0.5); "
            "gamma (gamma 0.1-9.99, optional red/green/blue overrides, "
            "default 1); "
            "pixelate (factor 2-64, default 16); "
            "hue (hue angle in degrees -360 to 360, default 0; saturation "
            "and brightness -1 to 1, defaults 1 and 0); "
            "deinterlace (no parameters; yadif, default send_frame mode); "
            "reverse (no parameters; also reverses the audio when "
            "present). An optional 'preset' ('cinematic', 'social', 'vhs', "
            "or 'bw') expands to a base effect list that is applied first, "
            "with any explicit 'effects' appended after it; 'effects' may "
            "be omitted (or empty) when a preset is given. The result is "
            "re-encoded once (libx264 CRF 18 + AAC 192k) with any audio "
            "preserved. Inputs must live under input/footage/ or "
            "input/resources/<category>/, or output/ (earlier renders chain in). "
            "Output is a bare filename inside output/ (default: <input stem>"
            "_combined.mp4) and is never overwritten."
        ),
    )
    def combine_effects(
        input: str,
        effects: list[dict[str, Any]] | None = None,
        output_name: str | None = None,
        preset: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        if effects is None:
            effects = []
        if not isinstance(effects, list):
            raise ToolError("effects must be a list of effect objects")
        expanded: list[dict[str, Any]] = []
        preset_key: str | None = None
        if preset is not None:
            preset_key = str(preset).strip().lower()
            if preset_key not in _COMBINE_PRESETS:
                raise ToolError(
                    f"unknown preset {preset!r}; available presets: "
                    f"{', '.join(sorted(_COMBINE_PRESETS))}"
                )
            expanded.extend(dict(spec) for spec in _COMBINE_PRESETS[preset_key])
        expanded.extend(effects)
        if not expanded:
            raise ToolError(
                "effects must contain at least one effect object "
                "(or pass a 'preset')"
            )
        effects = expanded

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
            kind = _EFFECT_ALIASES.get(kind, kind)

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
            elif kind == "speed":
                factor = _check_speed_factor(
                    "speed.factor", spec.get("factor", 1.0)
                )
                if not math.isclose(factor, 1.0):
                    video_filters.append(f"setpts=PTS/{factor:g}")
                    if has_audio:
                        audio_filters.extend(_atempo_chain(factor))
            elif kind == "rotate":
                rotation = _check_rotate_angle(
                    "rotate.angle", spec.get("angle")
                )
                video_filters.extend(_rotate_filters(rotation))
            elif kind == "flip":
                horizontal = _check_flip_flag(
                    "flip.horizontal", spec.get("horizontal", False)
                )
                vertical = _check_flip_flag(
                    "flip.vertical", spec.get("vertical", False)
                )
                video_filters.extend(_flip_filters(horizontal, vertical))
            elif kind == "letterbox":
                video_filters.append(_build_letterbox_filter(spec, summary))
            elif kind == "vignette":
                video_filters.append(_build_vignette_filter(spec))
            elif kind == "colortemperature":
                video_filters.append(_build_temperature_filter(spec))
            elif kind == "loudnorm":
                if not has_audio:
                    raise ToolError(
                        f"effects[{index}] (loudnorm) needs an audio "
                        f"stream, but {input!r} has none"
                    )
                audio_filters.append("loudnorm")
            elif kind == "echo":
                if not has_audio:
                    raise ToolError(
                        f"effects[{index}] (echo) needs an audio stream, "
                        f"but {input!r} has none"
                    )
                audio_filters.append(_build_echo_filter(spec))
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
            elif kind == "grain":
                video_filters.append(_build_grain_filter(spec))
            elif kind == "tint":
                video_filters.append(_build_tint_filter(spec))
            elif kind == "gamma":
                video_filters.append(_build_gamma_filter(spec))
            elif kind == "pixelate":
                video_filters.append(
                    _build_pixelate_filter(spec, summary)
                )
            elif kind == "hue":
                video_filters.append(_build_hue_filter(spec))
            elif kind == "deinterlace":
                video_filters.append("yadif")
            elif kind == "reverse":
                video_filters.append("reverse")
                if has_audio:
                    audio_filters.append("areverse")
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
        if audio_filters and {"speed", "reverse"} & set(applied):
            audio_filters.insert(
                0,
                _whole_sound(duration) if "reverse" in applied else _SOUND_FROM_START,
            )
        if audio_filters:
            argv += ["-af", ",".join(audio_filters), *_AUDIO_ARGS]
        argv += [* _FASTSTART, str(out_path)]
        _run_ffmpeg_or_raise(argv)
        result = _render_result(resolved, out_path, tool="combine_effects")
        result["effects_applied"] = applied
        if preset_key is not None:
            result["preset"] = preset_key
        return result
