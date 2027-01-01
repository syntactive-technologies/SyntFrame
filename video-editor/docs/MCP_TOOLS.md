# MCP Tools Reference

All 70 tools are **implemented** and registered by `create_server()`
(`src/video_editor/server.py`) in this order: `list_input_files`,
`get_media_info`, `get_project_status` (M3 inspection), `trim_video`,
`concatenate_videos`, `extract_audio` (M4 editing), `extract_thumbnail`, `preview_frames`,
`apply_color`, `set_volume`, `fade`, `scale_video`, `crop_video`,
`apply_blur`, `apply_sharpen`, `set_speed`, `rotate_video`, `flip_video`,
`letterbox_video`, `apply_vignette`, `apply_color_temperature`,
`normalize_loudness`, `add_echo`, `apply_film_grain`, `apply_tint`,
`apply_gamma`, `apply_pixelate`, `blur_region`, `apply_hue`, `deinterlace`,
`reverse_video`, `combine_effects`, `apply_lut` (effects),
`list_output_files`, `get_output_info`, `delete_output`, `rename_output`
(M4 output), `add_captions` (captions), `compose_media`, `overlay_video`,
`wipe_video`, `spotlight_video`,
`annotate_video`, `replace_background`, `reframe_video` (composition), `analyze_audio`, `find_cut_points`, `create_subtitles`, `remove_pauses`, `create_montage`, `reduce_noise`, `stabilize_video` (analysis and repair), `register_asset`, `list_assets`,
`get_asset_info`,
`get_asset_history` (asset registry), and `create_timeline_project`,
`add_timeline_clip`, `update_timeline_clip`, `remove_timeline_clip`,
`set_timeline_clip_layout`, `set_timeline_title`, `remove_timeline_title`, `set_timeline_transition`, `add_timeline_track`, `build_timeline`, `list_timeline_projects`,
`get_timeline_project`, `delete_timeline_project`, `render_composite` (timeline). The server
identifies itself as **`video-editor` v0.1.0**.

All tools are read-only with respect to `input/`: renders are written only to
`output/`, timeline project plans to `projects/`, and registry state to
`.registry/`.
Every tool validates paths (see ARCHITECTURE.md § Path safety) and returns an
MCP tool error (`is_error`) with an actionable message on failure — never a raw
shell/FFmpeg dump. Signatures, return shapes, and error messages below match the
implementations in `src/video_editor/tools/`.

---

## Inspection

### `list_input_files` (M3)

Inventory of media files under `input/` (footage and resources), recursively.

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `category` | string | *(none)* | `footage` or one resource category (`images`, `audio`, `fonts`, `other`); trimmed and lowercased. Omit to list everything. |

**Returns:** `{category, count, files}` where `category` is the resolved value
or `"all"`, `count` is the number of files, and `files` is a list (sorted by
path) of `{path, size_bytes, extension}` — `path` is the project-relative POSIX
path, `extension` the lowercased suffix (e.g. `".mp4"`). Empty list when none.

**Errors:** unknown `category`.

### `get_media_info` (M3)

Probe one input media file with ffprobe and return a typed summary.

| Param | Type | Notes |
| --- | --- | --- |
| `path` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |

**Returns:** `{path, size_bytes, format, video, audio, other_streams}` — the
shared probe summary (see Conventions) plus the project-relative `path` and the
file's `size_bytes`. Phones often store upright video sideways, with a
`rotation`; `width` and `height` are the size as shown.

**Errors:** path-safety violations; file not found; ffprobe failure (the message
carries a tail of ffprobe's stderr); unparsable ffprobe JSON.

### `get_project_status` (M3)

Snapshot of server identity, project readiness, toolchain, input counts, and the
current output inventory. Read-only; safe to call at any time.

**Returns:**

```jsonc
{
  "server": {"name": "video-editor", "version": "0.1.0"},
  "project_root": "<absolute project root>",
  "directories": {"input/footage": true, "input/resources": true,
                  "input/resources/images": true, /* …audio, fonts, other… */
                  "output": true},
  "toolchain": {"status": "ok", "ffmpeg": "<version>", "ffprobe": "<version>"},
  "inputs": {"footage": 0, "images": 0, "audio": 0, "fonts": 0, "other": 0, "total": 0},
  "outputs": [{"path": "output/…", "size_bytes": 0, "modified_at": "…"}],
  "generated_at": "<UTC ISO-8601, second precision>"
}
```

`directories` covers the six guaranteed project dirs plus `output/`. When the
FFmpeg toolchain cannot be located, `toolchain` is
`{"status": "unavailable", "detail": "…"}` instead. Degrades gracefully — it
reports what is missing rather than failing.

---

## Editing

### `trim_video` (M4)

Cut `[start, end)` out of an input clip and render it into `output/`. The
segment is re-encoded frame accurately (libx264/aac; see DECISIONS.md D-013).

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `start` | number | Seconds, `>= 0`, finite. |
| `end` | number | Seconds, `> start`, finite, not beyond the input's probed duration. |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_trimmed.mp4` (D-015). |

Behavior: always re-encodes for a frame-accurate cut; refuses to overwrite an
existing output.

**Returns:** `{input, output, output_size_bytes, start, end,
requested_duration_seconds, output_duration_seconds?}` —
`output_duration_seconds` is present only when the rendered file probes cleanly.

**Errors:** input missing/not media; `start`/`end` invalid or out of range;
output name invalid or already exists; FFmpeg failure (with stderr tail).

### `concatenate_videos` (M4)

Join two or more input clips, in order, into one video rendered into `output/`.

| Param | Type | Notes |
| --- | --- | --- |
| `inputs` | string[] | At least 2 paths, order = join order; each must resolve under `input/` and have exactly one video stream. |
| `output_name` | string | Optional; bare filename in `output/`, default `<first stem>_concat.mp4` (D-015). |

Behavior: probes every input first. When all inputs are compatible — same video
codec, resolution, frame rate, and pixel format, and the same audio codec,
channels, and sample rate — the join is a stream copy; otherwise the inputs are
re-encoded and normalized to the first input's geometry (D-013). Inputs without
audio are padded with exact-length silent audio (D-016). Refuses to overwrite.
Audio sample rate: the re-encode path normalizes audio to AAC 44.1 kHz; the
stream-copy path preserves each input's original sample rate. That divergence
is by design (M5.4).

**Returns:** `{input, output, output_size_bytes, output_duration_seconds?,
method, inputs, count}` where `method` is `"copy"` or `"re-encode"`, `inputs`
lists the resolved input paths in join order, and `input` is the first input.

**Errors:** fewer than 2 inputs; any input missing/not media; an input without
exactly one video stream; output name invalid or already exists; FFmpeg failure.

### `extract_audio`

Pull the first audio stream out of an input (video or audio) into `output/`,
dropping the video stream. The output format follows the filename extension.

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist, and contain an audio stream. |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_audio.mp3` (D-015). The extension selects the container/encoder: `.mp3` (MP3 q2), `.m4a`/`.mp4`/`.aac` (AAC 192k), `.wav` (PCM s16le), `.flac` (FLAC), `.opus`/`.ogg` (Opus 192k). |

Behavior: `-vn -map 0:a:0`. The stream is stream-copied when its codec already
matches the requested container (aac → `.m4a`/`.mp4`/`.aac`, mp3 → `.mp3`,
pcm_s16le → `.wav`, flac → `.flac`, opus → `.opus`/`.ogg`), and re-encoded
otherwise. Refuses to overwrite.

**Returns:** the shared render result (see Conventions) plus `method` —
`"copy"` or `"re-encode"` — and `audio_codec`, the codec of the rendered
audio stream.

**Errors:** input missing/not media; no audio stream; unsupported extension;
output name invalid or already exists; FFmpeg failure.

---

## Effects

### `extract_thumbnail`

Grab a single frame from an input media file and save it as a PNG in `output/`.
No video re-encode — the frame is extracted directly.

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `time_seconds` | number | Optional; seconds of the frame to grab (default `1.0`; `null` uses the default). `>= 0`, finite; clamped to the input's duration. |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_thumb.png` (D-015). |

Behavior: extracts the frame at `time_seconds` as a PNG; refuses to overwrite an
existing output.

**Returns:** `{input, output, output_size_bytes, time_seconds}` — `time_seconds`
is the frame time used (after clamping).

**Errors:** input missing/not media; `time_seconds` invalid or negative; output
name invalid or already exists; FFmpeg failure (with stderr tail).

### `preview_frames`

Build a contact-sheet PNG of the input video: one tile per timestamp, laid out
in a grid. No video re-encode.

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `timestamps` | number[] | Non-empty list of seconds; finite, `>= 0`; each clamped to the input's last frame. |
| `tile_width` | number | Optional; tile width in px (default `480`; `>= 2`). |
| `columns` | number | Optional; tiles per row (default `min(len(timestamps), 4)`; `>= 1`). |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_preview.png` (D-015). |

Behavior: grabs one frame per timestamp, scales it to `tile_width` (aspect
preserved, height forced even), and tiles them into a single PNG with FFmpeg's
`tile` filter; refuses to overwrite.

**Returns:** `{input, output, output_size_bytes, timestamps,
clamped_to_duration, tile_width, tile_height, columns, rows}` — the frame times
used, clamping information against the input's duration, and the contact-sheet
grid geometry.

**Errors:** input missing/not media; no video stream; invalid `timestamps`
(empty, non-finite, or negative); invalid `tile_width`/`columns`; output name
invalid or already exists; FFmpeg failure.

### `apply_color`

Adjust brightness, contrast, and saturation with FFmpeg's `eq` filter.

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `brightness` | number | `[-1, 1]`, default `0`. |
| `contrast` | number | `[0, 2]`, default `1`. |
| `saturation` | number | `[0, 3]`, default `1`; `0` produces grayscale. |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_color.mp4` (D-015). |

Behavior: single re-encode (libx264 CRF 18 + AAC 192k); the audio stream is
preserved; refuses to overwrite.

**Returns:** the shared render result (see Conventions).

**Errors:** input missing/not media; out-of-range `brightness`/`contrast`/
`saturation`; output name invalid or already exists; FFmpeg failure.

### `set_volume`

Scale the audio volume of an input clip. The video stream is copied untouched.

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `volume` | number | Multiplier `>= 0`: `1.0` keeps the original, `0.5` halves it, `0` mutes, `2.0` doubles. |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_volume.mp4` (D-015). |

Behavior: only the audio track is re-encoded (AAC 192k); the video stream is
stream-copied; the input must have an audio stream; refuses to overwrite.

**Returns:** the shared render result (see Conventions).

**Errors:** input missing/not media; `volume` invalid or negative; input has no
audio stream; output name invalid or already exists; FFmpeg failure.

### `fade`

Fade the video (and the audio, when present) in from black and/or out to black.

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `fade_in` | number | Seconds of fade-in starting at `0`; `>= 0`, default `0`. |
| `fade_out` | number | Seconds of fade-out ending at the input's duration; `>= 0`, default `0`. |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_fade.mp4` (D-015). |

Behavior: at least one of `fade_in`/`fade_out` must be `> 0`, and neither may
exceed the input's probed duration. Video is faded with `fade`, audio with
`afade` when present; re-encoded (libx264 CRF 18 + AAC 192k); refuses to
overwrite.

**Returns:** the shared render result (see Conventions).

**Errors:** both durations zero; either exceeds the input's duration; duration
could not be probed; output name invalid or already exists; FFmpeg failure.

### `scale_video`

Resize a video to a new width and/or height.

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `width` | number | Optional; target width in px, integer `>= 2`. |
| `height` | number | Optional; target height in px, integer `>= 2`. |
| `fps` | number | Optional (M5.4); target frame rate, a number `> 0`. Omit to preserve the source frame rate. |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_scaled.mp4` (D-015). |

Behavior: at least one of `width`/`height` must be given; the missing dimension
is derived to preserve the source aspect ratio and forced to even (yuv420p).
Re-encoded (libx264 CRF 18 + AAC 192k); audio preserved; refuses to overwrite.
When `fps` is given, an `fps` filter is chained after `scale`, so the output
frame rate is exactly the requested value (frames are dropped or duplicated to
match it); when it is omitted, the source frame rate is preserved (M5.4).

**Returns:** the shared render result (see Conventions).

**Errors:** neither dimension given; invalid dimension; output name invalid or
already exists; FFmpeg failure.
`fps` must be a number `> 0`; other values are rejected before any render.

### `crop_video`

Crop a rectangular region out of a video, optionally rescaling the crop.

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `x` | number | Top-left x of the crop box, integer `>= 0`. |
| `y` | number | Top-left y of the crop box, integer `>= 0`. |
| `width` | number | Crop width, integer `>= 2`. |
| `height` | number | Crop height, integer `>= 2`; the box must fit within the source frame (validated against the probed size). |
| `scale_width` | number | Optional; rescale width after cropping, integer `>= 2`. |
| `scale_height` | number | Optional; rescale height after cropping; the missing dimension preserves the cropped aspect ratio (forced to even). |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_cropped.mp4` (D-015). |

Behavior: `crop` filter (plus an optional `scale`); re-encoded (libx264 CRF 18
+ AAC 192k); audio preserved; refuses to overwrite.

**Returns:** the shared render result (see Conventions) plus `crop` —
`{x, y, width, height}`, the crop box applied.

**Errors:** crop box does not fit in the source frame; no video stream; invalid
dimensions; output name invalid or already exists; FFmpeg failure.

### `apply_blur`

Apply a Gaussian blur to the whole frame (`gblur`).

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `sigma` | number | Optional; blur strength in px, `> 0` and `<= 100` (default `5.0`; `null` uses the default). |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_blurred.mp4` (D-015). |

Behavior: single re-encode (libx264 CRF 18 + AAC 192k); audio preserved;
refuses to overwrite.

**Returns:** the shared render result (see Conventions) plus `sigma` — the blur
strength applied.

**Errors:** invalid `sigma`; output name invalid or already exists; FFmpeg
failure.

### `apply_sharpen`

Sharpen the luma channel with an unsharp mask (`unsharp`, fixed 5x5 kernel —
colors are not sharpened).

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `amount` | number | Optional; sharpen strength, `> 0` and `<= 5` (default `1.0`; `null` uses the default). |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_sharpened.mp4` (D-015). |

Behavior: single re-encode (libx264 CRF 18 + AAC 192k); audio preserved;
refuses to overwrite.

**Returns:** the shared render result (see Conventions) plus `amount` — the
sharpen strength applied.

**Errors:** invalid `amount`; output name invalid or already exists; FFmpeg
failure.

### `set_speed`

Change the playback speed (video via `setpts=PTS/factor`; audio via a chain
of `atempo` stages, each within `[0.5, 2.0]`).

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `factor` | number | Speed multiplier: `1.0` keeps the duration, `2.0` is twice as fast, `0.5` twice as slow. Must be between `0.1` and `10`. |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_speed.mp4` (D-015). |

Behavior: single re-encode (libx264 CRF 18 + AAC 192k); audio preserved;
when `factor` is exactly `1.0` no video/audio filter is applied at all.
Refuses to overwrite.

**Returns:** the shared render result (see Conventions) plus `factor` — the
speed multiplier applied.

**Errors:** `factor` out of range; output name invalid or already exists;
FFmpeg failure.

### `rotate_video`

Rotate by a right angle (`transpose`/`transpose=3`; 90 and 270 swap width and
height).

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `angle` | integer | Must be one of `90`, `180`, `270` degrees. |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_rotated.mp4` (D-015). |

Behavior: single re-encode (libx264 CRF 18 + AAC 192k); audio preserved;
refuses to overwrite.

**Returns:** the shared render result (see Conventions) plus `angle` — the
rotation applied.

**Errors:** `angle` not one of `90`, `180`, `270`; output name invalid or
already exists; FFmpeg failure.

### `flip_video`

Mirror the frame horizontally (`hflip`) and/or vertically (`vflip`).

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `horizontal` | boolean | Optional; mirror left-to-right (default `false`). |
| `vertical` | boolean | Optional; mirror top-to-bottom (default `false`). |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_flipped.mp4` (D-015). |

Behavior: single re-encode (libx264 CRF 18 + AAC 192k); audio preserved;
at least one of `horizontal`/`vertical` must be true. Refuses to overwrite.

**Returns:** the shared render result (see Conventions) plus `horizontal` and
`vertical` — the flips applied.

**Errors:** both flip flags false; output name invalid or already exists;
FFmpeg failure.

### `letterbox_video`

Add black bars (letterbox or pillarbox) with a centered `pad` filter.

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `width` | integer | Optional; target frame width in px (at least one of `width`/`height`; the missing dimension is derived from the source aspect ratio, rounded even). |
| `height` | integer | Optional; target frame height in px. |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_letterboxed.mp4` (D-015). |

Behavior: single re-encode (libx264 CRF 18 + AAC 192k); audio preserved;
target dimensions are forced even for H.264; the target must be at least as
large as the source in every dimension (letterbox only adds black bars, it
never crops). Refuses to overwrite.

**Returns:** the shared render result (see Conventions) plus `frame` —
`{width, height}`, the target frame applied.

**Errors:** neither dimension given; target smaller than the source in some
dimension; no video stream; output name invalid or already exists; FFmpeg
failure.

### `apply_vignette`

Darken the corners with the `vignette` filter.

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `angle` | number | Optional; vignette angle in radians, `> 0` and `<= pi` (default `pi/5`; `null` uses the default). |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_vignette.mp4` (D-015). |

Behavior: single re-encode (libx264 CRF 18 + AAC 192k); audio preserved;
refuses to overwrite.

**Returns:** the shared render result (see Conventions) plus `angle` — the
vignette angle applied.

**Errors:** invalid `angle`; output name invalid or already exists; FFmpeg
failure.

### `apply_color_temperature`

Shift the color temperature with the `colortemperature` filter.

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `temperature` | number | Optional; target color temperature in kelvin, `1000`–`40000` (default `6500`, roughly neutral — lower warms the image, higher cools it; `null` uses the default). |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_color_temp.mp4` (D-015). |

Behavior: single re-encode (libx264 CRF 18 + AAC 192k); audio preserved;
refuses to overwrite.

**Returns:** the shared render result (see Conventions) plus `temperature` —
the kelvin value applied.

**Errors:** `temperature` out of range; output name invalid or already
exists; FFmpeg failure.

### `normalize_loudness`

Normalize the loudness of the audio track with `loudnorm` (audio-only).

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist, and contain an audio stream. |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_loudnorm.mp4` (D-015). |

Behavior: the video stream is stream-copied (`-c:v copy`); only the audio is
re-encoded (AAC 192k). Refuses to overwrite.

**Returns:** the shared render result (see Conventions).

**Errors:** no audio stream; output name invalid or already exists; FFmpeg
failure.

### `add_echo`

Add an echo to the audio track (FFmpeg `aecho`, audio-only).

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist, and contain an audio stream. |
| `in_delay_ms` | integer | Primary echo delay in ms, `1`–`10000` (default `800`). |
| `decay` | number | Primary reflection intensity, `> 0` and `<= 1` (default `0.88`). |
| `out_delay_ms` | integer | Secondary echo delay in ms, `1`–`10000` (default `60`). |
| `out_decay` | number | Secondary reflection intensity, `> 0` and `<= 1` (default `0.4`). |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_echo.mp4` (D-015). |

Behavior: the video stream is stream-copied (`-c:v copy`); only the audio is
re-encoded (AAC 192k). The two taps are emitted as
`aecho=delays='<in>,<out>':decays='<decay>,<out_decay>'`. The echo tail
extends the audio beyond the input's video duration by the largest delay.
Refuses to overwrite.

**Returns:** the shared render result (see Conventions) plus `in_delay_ms`,
`decay`, `out_delay_ms`, `out_decay` — the echo parameters applied.

**Errors:** delays out of range; decays out of range; no audio stream; output
name invalid or already exists; FFmpeg failure.

### `apply_film_grain`

Apply film grain with the `noise` filter.

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `strength` | number | Grain strength, `1`–`100` (default `10`). |
| `temporal` | boolean | Animate the grain per frame (default `true`; `false` keeps a static grain). |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_grain.mp4` (D-015). |

Behavior: single re-encode (libx264 CRF 18 + AAC 192k); audio preserved;
emitted as `noise=alls=<strength>:allf=t` (`allf=u` when `temporal` is false).
Refuses to overwrite.

**Returns:** the shared render result (see Conventions) plus `strength` and
`temporal` — the grain parameters applied.

**Errors:** `strength` out of range; `temporal` not a boolean; output name
invalid or already exists; FFmpeg failure.

### `apply_tint`

Tint the image toward a color with the `colorize` filter (requires FFmpeg
≥ 5.1).

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `hue` | number | Tint hue in degrees, `0`–`360` (default `20`). |
| `saturation` | number | Tint intensity, `0`–`1` (default `1`). |
| `lightness` | number | Tint lightness, `0`–`1` (default `0.5`). |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_tinted.mp4` (D-015). |

Behavior: single re-encode (libx264 CRF 18 + AAC 192k); audio preserved;
emitted as `colorize=hue=<hue>:saturation=<saturation>:lightness=<lightness>`.
Refuses to overwrite.

**Returns:** the shared render result (see Conventions) plus `hue`,
`saturation`, `lightness` — the tint parameters applied.

**Errors:** `hue`, `saturation`, or `lightness` out of range; output name
invalid or already exists; FFmpeg failure.

### `apply_gamma`

Adjust the gamma per channel. The pinned FFmpeg build has no `gamma`
filter, so this uses `lutyuv` expression lookups with the gamma
semantics `out = in^gamma` (red→y, green→u, blue→v plane order).

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `gamma` | number | Base gamma, `0.1`–`9.99` (default `1`, neutral). |
| `red` | number | Optional; red-channel gamma, `0.1`–`9.99` (defaults to `gamma`). |
| `green` | number | Optional; green-channel gamma, `0.1`–`9.99` (defaults to `gamma`). |
| `blue` | number | Optional; blue-channel gamma, `0.1`–`9.99` (defaults to `gamma`). |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_gamma.mp4` (D-015). |

Behavior: single re-encode (libx264 CRF 18 + AAC 192k); audio preserved;
emitted as `lutyuv=y='255*pow(val/255,<red>)':u='255*pow(val/255,<green>)':v='255*pow(val/255,<blue>)'`
(`val` is the 0–255 plane value in `lutyuv` expressions), with each omitted
channel falling back to the base `gamma`. Refuses to overwrite.

**Returns:** the shared render result (see Conventions) plus `gamma`, `red`,
`green`, `blue` — always all four, with the channel defaults resolved.

**Errors:** `gamma` or a channel value out of range; output name invalid or
already exists; FFmpeg failure.

### `apply_pixelate`

Pixelate the image with a two-stage `scale` (neighbor downscale, upscale back).

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist, and contain a video stream. |
| `factor` | integer | Pixel size in pixels, `2`–`64` (default `16`). |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_pixelated.mp4` (D-015). |

Behavior: single re-encode (libx264 CRF 18 + AAC 192k); audio preserved;
emitted as `scale=<w/factor>:<h/factor>:flags=neighbor,scale=<w>:<h>:flags=neighbor`
(the intermediate size is clamped to at least 2 px). Refuses to overwrite.

**Returns:** the shared render result (see Conventions) plus `factor` — the
pixel size applied.

**Errors:** `factor` not an integer or out of range; no video stream; output
name invalid or already exists; FFmpeg failure.

### `reverse_video`

Play the clip backwards with the `reverse` filter.

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist, and contain a video stream. |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_reversed.mp4` (D-015). |

Behavior: single re-encode (libx264 CRF 18 + AAC 192k); when the input has an
audio track it is reversed too (`-af areverse`). FFmpeg's `reverse` filter
buffers the whole clip in memory, so keep inputs modest. Refuses to overwrite.

**Returns:** the shared render result (see Conventions).

**Errors:** no video stream; output name invalid or already exists; FFmpeg
failure.

### `blur_region`

Blur or pixelate one fixed rectangle of the frame and composite it back onto
the untouched frame.

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist, and contain a video stream. |
| `x` | integer | Left edge of the region in pixels, `>= 0`. |
| `y` | integer | Top edge of the region in pixels, `>= 0`. |
| `width` | integer | Region width in pixels, `>= 2`; must fit inside the source frame. |
| `height` | integer | Region height in pixels, `>= 2`; must fit inside the source frame. |
| `mode` | string | `blur` (default) or `pixelate`. |
| `sigma` | number | Blur strength in pixels, `> 0`, `<= 100` (default `5`); used when `mode` is `blur`. |
| `factor` | integer | Pixel block size in pixels, `2`–`64` (default `16`); used when `mode` is `pixelate`. |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_region_blurred.mp4` (blur) or `<input stem>_region_pixelated.mp4` (pixelate) (D-015). |

Behavior: the region is cropped, blurred (`gblur`) or pixelated (two-stage
neighbor `scale`, intermediate size clamped to at least 2 px), and overlaid at
the same coordinates in a single re-encode (libx264 CRF 18 + AAC 192k); audio
preserved. The region must lie fully inside the probed source frame. Fixed
coordinates only — no tracking. Refuses to overwrite.

**Returns:** the shared render result (see Conventions) plus `region` —
`{x, y, width, height, mode}` — and `sigma` (blur) or `factor` (pixelate).

**Errors:** `x`/`y` not integers or negative; `width`/`height` not integers or
below 2; region outside the source frame; unknown `mode`; `sigma`/`factor`
out of range; no video stream; output name invalid or already exists; FFmpeg
failure.

### `apply_hue`

Shift hue, saturation, and brightness with the FFmpeg `hue` filter.

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `hue` | number | Hue shift in degrees, `-360`–`360` (default `0`). |
| `saturation` | number | Saturation scale, `-1`–`1` (default `1`); negative values invert the hue range. |
| `brightness` | number | Brightness shift, `-1`–`1` (default `0`). |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_hue.mp4` (D-015). |

Behavior: single re-encode (libx264 CRF 18 + AAC 192k); audio preserved;
emitted as `hue=h=<hue>:s=<saturation>:b=<brightness>`. Refuses to overwrite.

**Returns:** the shared render result (see Conventions) plus `hue`,
`saturation`, and `brightness`.

**Errors:** any parameter non-finite or out of range; FFmpeg failure (e.g.
input without a video stream); output name invalid or already exists.

### `deinterlace`

Deinterlace with the FFmpeg `yadif` filter (default `send_frame` mode).

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist, and contain a video stream. |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_deinterlaced.mp4` (D-015). |

Behavior: single re-encode (libx264 CRF 18 + AAC 192k); audio preserved;
parameter-free `yadif`. Refuses to overwrite.

**Returns:** the shared render result (see Conventions).

**Errors:** no video stream; output name invalid or already exists; FFmpeg
failure.

### `combine_effects`

Apply several effects to one input in a single render.

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `effects` | object[] | Ordered list of effect objects, each with a `type`: `color` (`brightness`/`contrast`/`saturation`), `fade` (`fade_in`/`fade_out` seconds — at least one `> 0`, within the input's duration), `scale` (`width` and/or `height`), `volume` (multiplier `>= 0`; audio only — the input must have an audio track), `blur` (`sigma > 0`, `<= 100`, default `5`), `sharpen` (`amount > 0`, `<= 5`, default `1`), `speed` (`factor 0.1–10`; audio uses an `atempo` chain), `rotate` (`angle` one of `90`/`180`/`270`), `flip` (`horizontal`/`vertical` booleans — at least one true), `letterbox` (`width` and/or `height` px; adds black bars, never crops), `vignette` (`angle` in radians, `0 < a <= pi`, default `pi/5`), `colortemperature` (`temperature` kelvin `1000`–`40000`, default `6500`; `color_temperature` is accepted as an alias), `loudnorm` (audio only), `echo` (`in_delay_ms`/`out_delay_ms` `1`–`10000`, `decay`/`out_decay` `> 0` and `<= 1`; audio only), `grain` (`strength` `1`–`100`, default `10`; `temporal` boolean, default `true`), `tint` (`hue` `0`–`360`, default `20`; `saturation`/`lightness` `0`–`1`, defaults `1`/`0.5`; requires FFmpeg ≥ 5.1), `gamma` (`gamma` `0.1`–`9.99`, default `1`; optional `red`/`green`/`blue` overrides, same range, defaulting to the base), `pixelate` (`factor` integer `2`–`64`, default `16`; requires a video stream), `reverse` (no parameters; reverses the audio too when a track is present; buffers the whole clip in memory), `hue` (`hue` degrees `-360`–`360`, default `0`; `saturation`/`brightness` `-1`–`1`, defaults `1`/`0`), `deinterlace` (no parameters; `yadif`). |
| `preset` | string | Optional named base effect list — `cinematic`, `social`, `vhs`, or `bw` — expanded before validation and applied first, with explicit `effects` appended after it. `effects` may be omitted or empty when a preset is given. |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_combined.mp4` (D-015). |

Behavior: effects are applied in the given order and joined into one FFmpeg
filter graph; the result is re-encoded once (libx264 CRF 18 + AAC 192k) with
audio preserved. When no video filter is produced (e.g. `volume` only), the
video stream is stream-copied. A `reverse` entry also reverses the audio
(`areverse`) when the input has a track, and buffers the whole clip in
memory — keep inputs modest. A `preset` is shorthand for its built-in effect
list: the preset effects run first and any explicit `effects` are appended
after them. Refuses to overwrite.

**Returns:** the shared render result (see Conventions) plus `effects_applied` —
the list of applied effect types, in order — and `preset`, the preset name,
when a preset was used.

**Errors:** empty effect list (no preset and no `effects`); unknown `preset`;
entries that are not objects or have a missing/unknown `type`; `volume`,
`loudnorm`, or `echo` on an input without audio; `pixelate` or `reverse` on
an input without a video stream; fade durations outside the input's duration;
output name invalid or already exists; FFmpeg failure.

### `apply_lut`

Give a video the colour look of a LUT: a `.cube` file, as used by DaVinci
Resolve, Premiere, and cameras.

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `input` | string | *(required)* | Must live under `input/footage/`, `input/resources/<category>/`, or `output/`. |
| `lut` | string | *(required)* | The `.cube` file, for example `input/resources/other/look.cube`. |
| `strength` | number | `1` | Mixes the look with the original colours: above 0, up to 1. |
| `output_name` | string | `<stem>_lut.mp4` | Optional; bare filename in `output/`. |

- A LUT expects a certain kind of footage. One made for log footage makes
  normal video far too contrasty, and a creative look leaves log footage flat.
- 3D tables up to 129 points per side and 1D tables are supported, with an
  input range of 0 to 1. Files that combine a 1D and a 3D table are not.
- The colours are calculated in 16 bits; the result is 8-bit video.
- HD video that does not say how its colours are stored is read as BT.709, as
  players do.

**Returns:** the shared render result (see Conventions) plus `lut` and
`strength`.

**Errors:** no picture; not a `.cube` file, or an unusable one (the message
says what is wrong and on which line); `strength` out of range; output name
invalid or already exists; FFmpeg failure.

---

## Output

### `list_output_files` (M4)

Inventory of files under `output/`, recursively.

**Returns:** `{count, files}` where `files` is the shared output inventory (see
Conventions) sorted by path. Empty list when none.

### `get_output_info` (M4)

Probe a single rendered file inside `output/`.

| Param | Type | Notes |
| --- | --- | --- |
| `name` | string | Bare filename that exists in `output/`. |

**Returns:** `{name, path, size_bytes, format, video, audio, other_streams}` —
the shared probe summary (same shape as `get_media_info`) plus `name`, the
project-relative `path`, and `size_bytes`.

**Errors:** file not found; name invalid (traversal/separator/drive).

### `delete_output` (M4)

Permanently delete a single file inside `output/`. The deletion cannot be
undone; use `list_output_files` to find candidates.

| Param | Type | Notes |
| --- | --- | --- |
| `name` | string | Bare filename that exists in `output/`; traversal and absolute paths rejected. |

**Returns:** `{name, path, deleted_bytes}` — `path` is the project-relative path
of the deleted file.

**Errors:** name invalid; file not found; OS deletion failure.

### `rename_output` (M4)

Rename a file inside `output/` (same directory, new bare filename). Outputs are
never overwritten, so the target must not already exist.

| Param | Type | Notes |
| --- | --- | --- |
| `name` | string | Source bare filename that exists in `output/`. |
| `new_name` | string | Target bare filename inside `output/`; must not already exist. |

**Returns:** `{old_name, new_name, path, size_bytes}` — `path` is the
project-relative path after the rename.

**Errors:** source missing; either name invalid; `new_name` identical to the
current name; target already exists; OS rename failure.

---

## Captions

### `add_captions`

Burn captions/subtitles into an input video with FFmpeg `drawtext`.

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `captions` | object[] | Required unless `subtitle_file` is given. List of caption objects: required `text` (non-empty string) and `start` plus either `end` or `duration` (seconds; `end` is clamped to the input's duration, `start` must be before it). Optional per caption: `preset` (`subtitle`/`lower_third`/`karaoke`/`news`/`minimal`; base styling that explicit fields override), `font` (installed font name like `arial`, `georgia bold`, `impact`, or a font file path; on Linux names are looked up with fontconfig, and the common Windows names fall back to the closest installed font), `size` (font height in px, 1–1000, default `64`), `color` (`#RRGGBB(AA)`, `0xRRGGBB(AA)`, or a named color; default white), `opacity` (text opacity 0–1, default `1`; needs a hex/`0x` `color`), `text_transform` (`none`/`upper`/`lower`/`title`, default `none`), `max_chars_per_line` (word-wrap at this width, 4–500), `outline_width` (0–20, default `3`), `outline_color` (default black), `box_color` (optional background box behind the text), `box_padding` (box padding in px, 0–100, default `12`; only with a box), `box_opacity` (0–1; makes the box semi-transparent, or adds a black scrim when `box_color` is absent; needs a hex/`0x` `box_color` to set alpha), `align` (`top`/`center`/`bottom`, default `bottom`), `halign` (`left`/`center`/`right`, default `center`), `offset_x`/`offset_y` (signed px shift, −1000–1000, default `0`), `margin_x`/`margin_y` (extra safe-margin px, 0–1000, default `0`), `bold`/`italic` (booleans, default `false`; fall back to the base font when it has no such variant), `shadow` (boolean, default `false`) with `shadow_color` (default black), `shadow_x`/`shadow_y` (−50–50, default `2`), `shadow_blur` (0–20, default `0`; approximated — FFmpeg `drawtext` shadows are hard-edged), `fade_in`/`fade_out` (seconds, 0 to the caption duration, default `0`), `slide_in`/`slide_out` (seconds, default `0`; horizontal, from the left in and to the right out) with `slide_distance` (px, 1–500, default `60`), and `rotation` (degrees, −180–180, default `0`; must be `0` — this FFmpeg build's drawtext has no rotation option). The `effects` key is reserved for a future release and is rejected today. |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_captions.mp4` (D-015). |
| `subtitle_file` | string | Optional; an `.srt` file under `input/footage/`, `input/resources/<category>/` (such as `other`), or `output/`. Can be combined with `captions`. |
| `subtitle_style` | object | Optional, with `subtitle_file`; any of the caption fields above except `text`, `start`, `end`, and `duration`, applied to every subtitle. Also `highlight_color`: the color of the word being said (see below). |

Behavior: captions are burned in as `drawtext` overlays; re-encoded (libx264
CRF 18 + AAC 192k); audio preserved; refuses to overwrite.

**Subtitle files.** The times and texts come from the file:

```json
{
  "input": "input/footage/interview.mp4",
  "subtitle_file": "input/resources/other/interview.srt",
  "subtitle_style": {"color": "yellow", "box_opacity": 0.5}
}
```

- Without a `size` the text is 1/18 of the shorter side of the picture (60 px at
  1080p), and lines that would not fit are wrapped. `max_chars_per_line` wraps
  every subtitle at that width instead.
- Subtitles that overlap in time are stacked. Formatting such as `<i>` and
  `{\an8}` is removed.
- Subtitles without text, or after the end of the video, are skipped and counted
  in `subtitles_skipped`. Fades and slides are shortened for short subtitles.
- `highlight_color` shows each word in that color while it is said, as is usual
  in short vertical videos. It needs the time of each word: make the file with
  `create_subtitles` and `word_times: true`. A word stays lit until the next one.
- Files can be UTF-8, UTF-16, or the older Western Windows encoding. Letters the
  font does not have appear as empty boxes; choose a `font` that has them.

**Returns:** the shared render result (see Conventions) plus `caption_count`;
`end_clamped_to_duration` is added (`true`) when any caption `end` was clamped
to the input's duration. With a subtitle file, `subtitle_file` and
`subtitles_skipped` are added.

**Errors:** duration could not be probed; neither `captions` nor
`subtitle_file`; not an `.srt` file, or one with an unreadable time range (the
message names the line); no subtitle inside the video;
`highlight_color` with a file that has no word times; invalid caption shapes or timing (see
above); output name invalid or already exists; FFmpeg failure.

---

## Composition

### `compose_media`

Layer background music, sound effects, and image overlays onto an input video in
a single FFmpeg render (one re-encode).

| Param | Type | Notes |
| --- | --- | --- |
| `input` | string | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and exist. |
| `music` | object | Optional; `{file, mode?, volume?, start?, start_in_track?, duck_db?}` — one background track. `mode`: `mix` (default) layers it over the video's existing audio; `replace` swaps the audio track for it. The track is looped to cover the full duration. `volume` 0–2 (default `0.5` in mix mode, `1.0` in replace mode). `start` optionally delays where the music enters the video timeline (seconds, inside the input duration); `start_in_track` optionally seeks into the music track itself before it loops (seconds, inside the track duration) — use it to start a short clip part-way through a long track. `duck_db` (0–40, default `0` = off) lowers the music by that many decibels while the video's own audio is active; see below. |
| `sound_effects` | object[] | Optional; `{file, start, volume?}` clips played additively on top of the audio at `start` (seconds; must be inside the input's duration). |
| `images` | object[] | Optional; `{file, start, end?, mode?, position?, width_pct?}` stills shown over the footage. `mode`: `full` covers the whole frame (cover-cropped); `embed` (default) shows a picture-in-picture box. `position`: `top-left`/`top-right`/`bottom-left`/`bottom-right`/`center` (default `top-right`). `width_pct`: box width as a percent of the frame width (5–100, default `30`, embed mode only). `end` is optional and clamps to the input's duration. |
| `output_name` | string | Optional; bare filename in `output/`, default `<input stem>_composed.mp4` (D-015). |

Behavior: at least one of `music`/`sound_effects`/`images` is required. All
resource files must live under `input/footage/`, `input/resources/<category>/`,
or `output/` (earlier renders chain in). Refuses to overwrite.

**Ducking.** With `duck_db` the music makes room for the video's own audio, such
as someone speaking; `12` is a good start. The music is down when the sound
starts, stays down in pauses of up to 1.5 seconds, and comes back over 0.8
seconds.

```json
{
  "input": "input/footage/interview.mp4",
  "music": {"file": "input/resources/audio/theme.mp3", "volume": 0.4, "duck_db": 12}
}
```

- Sound is detected by level, not by voice: quiet room noise is ignored, but
  loud traffic lowers the music too.
- Only the video's own audio counts, not `sound_effects`. For a separate
  narration file, add it with one `compose_media` call, then add the music to
  that render.
- It needs `mode: "mix"` and an input with audio.

**Returns:** the shared render result (see Conventions) plus `music_mode` (when
music is used), `music_ducked_seconds` (with `duck_db`; how long the music made
room), `sound_effect_count`, and `image_count`.

**Errors:** none of the three layers specified; duration could not be probed; no
video stream; invalid resource paths or layer specs; output name invalid or
already exists; FFmpeg failure.

### `overlay_video`

Composite one video on top of another as picture-in-picture in a single FFmpeg
render (one re-encode) — the video-on-video counterpart of `compose_media`'s
image embed mode, which only accepts stills (D-024).

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `background` | string | *(required)* | The base clip. Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and have a video stream. |
| `overlay` | string | *(required)* | The picture-in-picture clip, also requiring a video stream. |
| `position` | string | `top-right` | `top-left` / `top-right` / `bottom-left` / `bottom-right` / `center`. |
| `width` | number | *(none)* | Overlay box width in pixels (whole number, >= 2); must not exceed the background frame width. Provide at most one of `width` or `scale`. |
| `scale` | number | *(none)* | Overlay box width as a fraction of the background width (0 < scale <= 1). Provide at most one of `width` or `scale`. |
| `margin` | number | `24` | Gap between the box and the frame edge, in whole pixels (>= 0). |
| `start_time` | number | `0.0` | Seconds into the background where the overlay appears; must be inside the background's probed duration. |
| `duration` | number | *(none)* | How long the overlay runs in seconds; when omitted it is the rest of the overlay clip. Always clamped so the window ends within the background's duration. |
| `audio_mode` | string | `background` | `background` keeps the background's audio track; `mix` blends both tracks (the overlay track is delayed to its entry time); `overlay` keeps only the overlay's track (requires an audio stream); `none` drops audio. |
| `output_name` | string | `<background stem>_overlay.mp4` | Optional; bare filename in `output/` (D-015). |

Behavior: aspect ratio is always preserved (height is forced even for H.264);
when the two clips' frame rates differ, the overlay is converted to the
background's rate before compositing; inputs are only ever read (D-004);
refuses to overwrite (D-003).

**Returns:** the shared render result (see Conventions) plus `overlay`
(project-relative), `position`, `width_px`, `margin`, `start_time`, `duration`
(the effective window actually rendered), and `audio_mode`.

**Errors:** input without a video stream (for either role); background duration
could not be probed; unknown `position` or `audio_mode`; both `width` and
`scale` given; `width` not a whole number, < 2, or wider than the background;
`scale` outside (0, 1]; `margin` < 0; `start_time` < 0 or beyond the
background's duration; `duration` <= 0 or ending after the background's
duration; `audio_mode` `overlay` on an overlay without an audio stream; output
name invalid or already exists; FFmpeg failure.

### `wipe_video`

Join two videos with a transition in a single FFmpeg render. The outgoing
clip plays alone until `duration` seconds before its end; during that window
the incoming clip progressively takes over; the incoming clip then plays
alone to its end. Output duration is `outgoing + incoming - duration`, so
`duration` must be `> 0` and no longer than the shorter input. Implemented
with FFmpeg's `xfade` filter; both clips are first normalised onto the
outgoing clip's resolution and frame rate (aspect preserved, centred on a
black pad), so the inputs may differ in size and frame rate. `transition`
selects the family: `wipe` (a straight moving boundary — the before/after
reveal), `slide` and `smooth` (the incoming clip slides in with a hard or
feathered edge) take a `direction` (travel direction; `left_to_right` maps
to `*right`, `top_to_bottom` to `*down`, etc.), while `fade`, `dissolve`,
`fadeblack`, `fadewhite`, and `fadegrays` are direction-independent and
ignore `direction`. The wipe/slide edge is a hard edge — `xfade` has no
boundary-line option, so no coloured boundary line is drawn. In a
timeline project, use `set_timeline_transition` for the same transitions.

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `outgoing` | string | *(required)* | The clip being replaced (visible at the start). Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in) and have a video stream. |
| `incoming` | string | *(required)* | The clip revealed by the wipe (fills the frame at the end). Same input rules as `outgoing`. |
| `duration` | number | `1.0` | Transition length in seconds; must be `> 0` and `<= min(outgoing duration, incoming duration)`. |
| `transition` | string | `wipe` | Transition family: `wipe`, `slide`, or `smooth` (directional), or `fade`, `dissolve`, `fadeblack`, `fadewhite`, or `fadegrays` (direction-independent). |
| `direction` | string | `left_to_right` | Travel direction for `wipe`/`slide`/`smooth`: `left_to_right`, `right_to_left`, `top_to_bottom`, or `bottom_to_top`. Ignored for the direction-independent transitions. |
| `audio_mode` | string | `mix` | `mix` crossfades the two tracks (outgoing fades out, incoming fades in from the transition start); `outgoing` keeps only the outgoing track; `incoming` keeps only the incoming track (requires an audio stream); `none` drops audio. |
| `output_name` | string | `<outgoing stem>_<transition>.mp4` | Optional; bare filename in `output/` (D-015). |

Behavior: inputs are only ever read (D-004); refuses to overwrite (D-003).

**Returns:** the shared render result (see Conventions) plus `outgoing`
(project-relative), `incoming`, `transition`, `direction` (`null` for the
direction-independent transitions), `duration` (the transition length),
`transition_start` (seconds into the outgoing clip where the transition
begins), `audio_mode`, `width`, `height`, and `fps` (the outgoing clip's
geometry, which the output is normalised to).

**Errors:** input without a video stream (for either role); duration of either
input could not be probed; unknown `transition`, `direction`, or
`audio_mode`; `duration` not a number, `<= 0`, or longer than the shorter
input; outgoing resolution or frame rate could not be probed; `audio_mode`
`outgoing` on an outgoing clip without an audio stream, or `incoming` on an
incoming clip without one; output name invalid or already exists; FFmpeg
failure.

### `spotlight_video`

Draw the viewer's attention to a detail, documentary style, in one call: the
video plays to `time_seconds`, that frame freezes, everything except a circle
or rectangle is dimmed, the picture slowly zooms towards the detail and back
out, and playback resumes from the same source frame. The output is
`freeze_duration` longer than the input; footage outside the freeze keeps its
frames and timing.

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `input` | string | *(required)* | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` and have a video stream. |
| `time_seconds` | number | *(required)* | When the freeze begins; `>= 0` and before the end of the video. Snapped to the nearest frame. |
| `x`, `y` | number | *(required)* | Centre of the detail as fractions of the frame, `0`-`1` (`0,0` is top left). |
| `shape` | string | `circle` | `circle` or `rectangle`. |
| `highlight_width` | number | `0.25` | Circle: diameter as a fraction of the frame's **shorter side**. Rectangle: fraction of the frame width. |
| `highlight_height` | number | same as `highlight_width` | Rectangle only: fraction of the frame height. Rejected for a circle. |
| `dim_strength` | number | `0.65` | `0` (no dimming) to `1` (black) outside the highlight. |
| `zoom` | number | `2.0` | `1` (no zoom) to `5`. The highlight must still fit at full zoom: `size * zoom <= 1`. |
| `freeze_duration` | number | `4.0` | Seconds added; `> 0`, `<= 60`, and at least 3 frames. Rounded to whole frames. |
| `zoom_in_duration` | number | 40% of the freeze | Must fit in the freeze together with `zoom_out_duration`; the time left is held at full zoom. |
| `zoom_out_duration` | number | 40% of the freeze | As above. |
| `output_name` | string | `<input stem>_spotlight.mp4` | Optional; bare filename in `output/` (D-015). |

Example: "at 12 seconds, freeze the frame, highlight the watch on the person's
wrist, zoom in, then return to normal playback". Run `extract_thumbnail` at
`time_seconds: 12` to find the watch, then:

```json
{
  "input": "input/footage/interview.mp4",
  "time_seconds": 12,
  "x": 0.62,
  "y": 0.71,
  "highlight_width": 0.2,
  "zoom": 2.5
}
```

Behavior: at full zoom the detail is centred, or as near as the frame edge
allows. The dimming fades in and out with the zoom (at most 0.5 s each way).
Audio is silent during the freeze and resumes from the same source moment,
with 10 ms fades at both cuts to avoid clicks; an input without audio stays
without audio. Refuses to overwrite (D-003). Variable-frame-rate input is
converted to a constant rate, and a circle appears oval on video with
non-square pixels.

**Returns:** the shared render result (see Conventions) plus `freeze_start`,
`freeze_end` and `freeze_duration` (seconds in the output, after snapping to
frames), `zoom`, `zoom_in_duration`, `zoom_out_duration`, `dim_strength`, and
`highlight` (`shape`, `x`, `y`, `width`, `height`).

**Errors:** no video stream; frame rate or duration could not be probed;
`time_seconds` negative or without a video frame; a parameter outside its
range; unknown `shape`; `highlight_height` with a circle; a highlight that
does not fit at full zoom; zoom phases longer than the freeze; output name
invalid or already exists; FFmpeg failure.

### `annotate_video`

Point something out on a freeze-frame, in one call: the video plays to
`time_seconds`, that frame freezes and its colours are muted, a circle or
arrow is drawn onto it, an optional label appears, and playback resumes from
the same source frame. The output is `freeze_duration` longer than the input;
footage outside the freeze keeps its frames and timing. To dim and zoom
instead, use `spotlight_video`.

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `input` | string | *(required)* | Must resolve under `input/footage/`, `input/resources/<category>/`, or `output/` and have a video stream. |
| `time_seconds` | number | *(required)* | When the freeze begins; `>= 0` and before the end of the video. Snapped to the nearest frame. |
| `x`, `y` | number | *(required)* | The point to mark as fractions of the frame, `0`-`1` (`0,0` is top left). |
| `text` | string | *(none)* | Label, up to 100 characters, wrapped at 24 per line. |
| `marker` | string | `circle` | `circle` (around the point) or `arrow` (to the point). |
| `marker_size` | number | `0.25` | Circle diameter or arrow length as a fraction of the frame's **shorter side**, `0.05`-`0.8`. |
| `color` | string | `#FF3B30` | Marker colour: `#RRGGBB` or a named colour. |
| `saturation` | number | `0.5` | Colour left in the frozen picture: `0` is grayscale, `1` unchanged. |
| `freeze_duration` | number | `3.0` | Seconds added; `> 0`, `<= 60`, and at least 3 frames. Rounded to whole frames. |
| `font` | string | Arial | Label font: a name or font file path, as in `add_captions`. Without Arial the closest installed font is used. |
| `output_name` | string | `<input stem>_annotated.mp4` | Optional; bare filename in `output/` (D-015). |

Example, with an arrow and a label:

```json
{
  "input": "input/footage/interview.mp4",
  "time_seconds": 12,
  "x": 0.62,
  "y": 0.71,
  "marker": "arrow",
  "text": "Still wearing the watch"
}
```

Behavior: the marker takes 30% of the freeze to draw, at most 0.8 s, and the
label follows. Everything fades out before playback resumes. The arrow comes
from the side with the most room. The label sits at the arrow's tail, or below
a circle in the upper half of the frame and above one in the lower half, and
is kept inside the frame. Audio is handled as in `spotlight_video`. Refuses to
overwrite (D-003).

**Returns:** the shared render result (see Conventions) plus `freeze_start`,
`freeze_end`, `freeze_duration`, `marker`, `x`, `y`, `marker_size`, `color`,
`saturation`, and `text`.

**Errors:** no video stream; frame rate, size or duration could not be probed;
`time_seconds` negative or without a video frame; a parameter outside its
range; unknown `marker` or `font`; a transparent `color`; `text` too long;
output name invalid or already exists; FFmpeg failure.

### `replace_background`

Replace the green or blue screen behind a subject with another picture or
video. The share of screen colour in every pixel is calculated and replaced by
the same share of the background, so hair, soft edges, and glass keep their
transparency and lose the coloured fringe.

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `input` | string | *(required)* | The video with the screen. Must live under `input/footage/`, `input/resources/<category>/`, or `output/`. |
| `background` | string | *(required)* | An image or a video. It fills the frame (the edges may be cropped) and repeats when it is too short. Its sound is not used. |
| `screen` | string | `auto` | `auto`, `green`, or `blue`. |
| `tolerance` | number | `0.5` | 0–1. Raise it when parts of the screen stay visible; lower it when the subject becomes see-through or fine hair disappears. |
| `output_name` | string | `<stem>_background.mp4` | Optional; bare filename in `output/`. |

- The colour and brightness of the screen are measured in five frames. Uneven
  light is fine for solid subjects, but see-through parts are only exact on an
  evenly lit screen.
- Things in the subject with the colour of the screen become see-through too.
- Things beside the screen stay visible. Crop them off first with `crop_video`.
- The sound, size, and frame rate of the input are kept. An odd width or height
  is trimmed by one pixel.

**Returns:** the shared render result (see Conventions) plus `background`,
`screen` (`green` or `blue`), `screen_color`, and `tolerance`.

**Errors:** no green or blue screen found (it must cover at least 5% of the
picture); an input or background without a picture; values out of range; output
name invalid or already exists; FFmpeg failure.

---

## Analysis

### `analyze_audio`

Analyze the audio track of any input media file: duration, an estimated tempo in
BPM (with confidence, beat period, and first-beat offset), detected onsets
(time and relative strength), and a loudness profile in half-second bins.
Read-only — nothing is written to `output/`.

| Param | Type | Notes |
| --- | --- | --- |
| `path` | string | Must live under `input/footage/`, `input/resources/<category>/`, or `output/` (earlier renders chain in); files without an audio track are rejected. |

Behavior: the first audio stream is decoded to mono 16-bit PCM at the analysis
rate and analyzed in-process (`src/video_editor/media/audio_analysis.py`); the
transient PCM file is deleted afterwards.

**Returns:** `{input, duration_seconds, tempo, onset_count, onsets_truncated,
onsets, loudness}` — `tempo` is the tempo estimate or `null` when no stable
tempo is detected; `onsets` is the capped list of `{time, strength}` entries and
`onsets_truncated` flags when more onsets were detected than reported.

**Errors:** path-safety violations; file not found; no audio stream; FFmpeg
failure during decode.

### `find_cut_points`

Find natural places to cut in a video or audio file: shot changes in the
picture and pauses in the sound. Read-only.

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `path` | string | *(required)* | Must live under `input/footage/`, `input/resources/<category>/`, or `output/`. |
| `min_pause` | number | `0.5` | Shortest pause to report, in seconds (0.2–60). |
| `scene_threshold` | number | `7` | Lowest score to report (1–100). Lower finds more, but also fast motion. |

```json
{
  "input": "input/footage/interview.mp4",
  "duration_seconds": 16.0,
  "scene_change_count": 1,
  "scene_changes": [{"time": 8.0, "frame": 200, "score": 21.8}],
  "pause_count": 2,
  "pauses": [
    {"start": 0.0, "end": 2.7, "duration": 2.7},
    {"start": 6.75, "end": 10.2, "duration": 3.45}
  ],
  "truncated": false
}
```

- **Shot changes** point at the first frame of the new shot. `frame` counts the
  file's own frames, so it can be used as `source_in_frame` or
  `source_out_frame` in a timeline; it is approximate for files with a variable
  frame rate. Only hard cuts are found, not fades or dissolves. A camera flash
  can be reported as a cut.
- **Pauses** are detected by level, so quiet room noise is a pause, but
  continuous music or traffic hides the pauses in speech. Times are accurate to
  about 0.05 seconds. Soft word endings can fall inside a pause, so leave about
  0.1 seconds on each side when cutting speech.
- `scene_changes` is `null` without a picture, and `pauses` is `null` without
  sound. Each list holds at most 500 entries; `truncated` tells when there were
  more, and the counts are always complete.

**Errors:** path-safety violations; file not found; not a video or audio file
with a known duration; values out of range; FFmpeg failure.

### `create_subtitles`

Recognise the speech in a video or audio file and write it as an `.srt` file,
which `add_captions` can burn in (`subtitle_file`).

It needs an optional package: install `syntframe[speech]`, or in a checkout run
`python -m pip install -r requirements-speech.txt`.
Recognition runs on this computer, and nothing is uploaded. The first use of a
model downloads it.

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `input` | string | *(required)* | Must live under `input/footage/`, `input/resources/<category>/`, or `output/`. |
| `language` | string | detected | A code such as `en`, `nl` or `de`. |
| `model` | string | `small` | `tiny` (75 MB), `base` (145 MB), `small` (480 MB), `medium` (1.5 GB), `turbo` (1.6 GB) or `large-v3` (3 GB). Larger ones make fewer mistakes, but are slower. |
| `line_length` | integer | what fits the picture, at most `42` | Letters per line (10–80). Vertical videos get shorter lines. |
| `lines` | integer | `2` | Lines per subtitle (1 or 2). |
| `word_times` | boolean | `false` | Also write the time of each word, for `highlight_color` in `add_captions`. |
| `output_name` | string | `<input stem>.srt` | Bare filename in `output/`. Never overwritten. |

- Names, rare words and unclear speech are often wrong. Read the text, and
  correct the file before burning it in.
- Subtitles end at pauses, sentences and clauses where possible, and stay on
  screen for at most about six seconds.
- With `word_times` every word has its time in front of it, such as
  `<00:00:01,500>Hello`. You can still correct the words. `add_captions` never
  shows these times, but other players may.
- Do this after cutting and reframing: the times and the line length depend on
  them.
- Recognition counts towards `VIDEO_EDITOR_EDIT_TIMEOUT` (600 seconds). Long
  recordings may need a smaller model or a higher limit.
- It uses the processor, not the graphics card.

**Returns:** `input`, `output`, `language`, `language_confidence` (0–1), `model`,
`word_times`, `subtitle_count`, and `subtitles`: `{start, end, text}`, at most 300.

**Errors:** the package is not installed; the model cannot be downloaded; no
sound, or no speech found; values out of range; output name invalid or already
exists.

### `create_montage`

Cut clips to the beat of a piece of music, in one render.

```json
{
  "clips": ["input/footage/beach.mp4", {"input": "input/footage/drone.mp4", "start": 12.5}],
  "music": "input/resources/audio/song.mp3",
  "beats_per_clip": 4,
  "duration": 30
}
```

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `clips` | (string \| object)[] | *(required)* | 1–50 videos in the order to show them: paths, or `{input, start}` with the second to begin at. |
| `music` | string | *(required)* | An audio file, or a video with sound. |
| `beats_per_clip` | integer | `4` | How long each clip shows (1–32). 4 is one bar in most music. |
| `duration` | number | `30` | Seconds (1–1200), approximately: the montage ends on a beat, or earlier when the music does. |
| `music_start` | number | `0` | Skip this many seconds of the music. The montage begins at the first bar after it. |
| `aspect` | string | that of the first clip | Such as `16:9` or `9:16`. |
| `resolution` | integer | that of the first clip | The shorter side, 240–2160. |
| `output_name` | string | `<music stem>_montage.mp4` | Bare filename in `output/`. Never overwritten. |

- The list of clips repeats until the montage is long enough, each time with
  another part of the clip. One long video is enough as well.
- Without `start`, the parts are spread over the clip. They avoid its own shot
  changes, which would be off the beat. With `start`, each turn continues where
  the last one stopped.
- Clips with another shape are cropped to fill the frame. Use `reframe_video`
  first to choose what stays in view. The sound of the clips is not used.
- Cuts are on the video frame nearest to the beat. The music fades out at the end.
- Very fast music can be counted at half its tempo. If the cuts come too slowly,
  use fewer `beats_per_clip`. Bars are taken to have four beats, and which beat
  starts them is a guess.

**Returns:** the shared render result without `input`, plus `music`,
`music_start` (where in the music it begins), `bpm`, `beats_clear` (`false` when
the music has no clear rhythm, so that the beats may be wrong), `width`,
`height`, `shot_count`, and `shots`: `{time, input, source_start}`.

**Errors:** no beat found; a clip without picture, or too short for its turn;
music without sound; more than 300 shots; values out of range; output name
invalid or already exists.

### `remove_pauses`

Cut the pauses out of a video or audio file with speech, in one render. To only
see where the pauses are, use `find_cut_points`.

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `input` | string | *(required)* | Must live under `input/footage/`, `input/resources/<category>/`, or `output/`. |
| `min_pause` | number | `0.7` | Shortest pause to cut, in seconds (0.2–60). |
| `keep_pause` | number | `0.3` | What stays of each pause, in seconds (0–10, less than `min_pause`). Half of it stays at the very beginning and end. |
| `quiet_db` | number | `24` | How much quieter than the speech a pause is (6–40). Lower it when pauses with room noise stay in; raise it when soft words disappear. |
| `output_name` | string | `<input stem>_tight.mp4` | `.m4a` for audio files, which can also be `.mp3`, `.wav`, `.flac` and so on. Never overwritten. |

- Pauses are found by level, so continuous music or loud noise hides them. Add
  music afterwards, and run `reduce_noise` first on a noisy recording.
- All times change: make captions after this step.
- Cuts fall on whole frames, and the sound follows the picture exactly. Sound is
  measured in steps of 0.05 seconds, so a pause can stay up to about 0.1 seconds
  longer than `keep_pause`.
- The picture jumps at each cut. The sound is blended for 0.02 seconds.

**Returns:** the shared render result (see Conventions) plus
`input_duration_seconds`, `pauses_cut`, `removed_seconds`, and `cuts`: the
removed parts as `{start, end}` in seconds of the input, at most 500.

**Errors:** no sound, or only silence; no pauses found; more than 700 pauses;
values out of range; output name invalid or already exists; FFmpeg failure.

### `reduce_noise`

Remove steady background noise, such as hiss, hum, or a fan, from a video or
audio file. The noise is learned from a pause in the recording.

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `input` | string | *(required)* | Must live under `input/footage/`, `input/resources/<category>/`, or `output/`. |
| `strength_db` | number | `12` | How much quieter the noise gets, in decibels (1–40). Above about 20, voices can start to sound hollow or watery. |
| `noise_start`, `noise_end` | number | *(automatic)* | A moment with only noise, in seconds, at least 0.3 apart. Pass both or neither. |
| `output_name` | string | *(none)* | Defaults to `<stem>_denoised.mp4`, or `.m4a` for an audio file. Audio files can also be written in the formats of `extract_audio`. |

- The picture is copied unchanged, and the sound stays in sync.
- The noise is taken next to the speech, because silence elsewhere, such as
  under a title card, can be quieter. With several pauses, one with a typical
  level is used.
- Changing noise such as traffic, wind, music, or other voices is not removed
  well.
- Use it before `normalize_loudness`, which would also make the noise louder,
  and before mixing in music.

**Returns:** the shared render result (see Conventions) plus `strength_db`,
`noise_level_db` (before), and `noise_sample` (`{start, end}`).

**Errors:** no sound; no pause to learn from (pass `noise_start` and
`noise_end`); no noticeable noise; values out of range; unsupported audio
extension; output name invalid or already exists; FFmpeg failure.

### `reframe_video`

Turn a video into another shape, for example a wide video into a vertical one
for phones.

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `input` | string | *(required)* | Must live under `input/footage/`, `input/resources/<category>/`, or `output/`. |
| `aspect` | string | `9:16` | `width:height`, such as `4:5`, `1:1` or `16:9`; from `1:4` to `4:1`. |
| `mode` | string | `crop` | `crop` fills the frame with a part of the picture. `blur` shows the whole picture on a blurred, darker copy of itself. |
| `focus_x`, `focus_y` | number | `0.5` | The point of the source to keep in the middle of a crop (0–1). |
| `focus_points` | object[] | none | Where to look from a moment on: `{time, x, y, move}`. |
| `resolution` | integer | `1080` | The shorter side of the result (240–2160), so 9:16 gives 1080x1920. |
| `output_name` | string | `<input stem>_reframed.mp4` | Bare filename in `output/`. Never overwritten. |

```json
{
  "input": "input/footage/interview.mp4",
  "focus_x": 0.3,
  "focus_points": [
    {"time": 4.2, "x": 0.7},
    {"time": 9, "x": 0.5, "move": 1.5}
  ]
}
```

- Here the view starts at 0.3, jumps to 0.7 at 4.2 seconds, and pans to the
  centre from 9 to 10.5 seconds. Jumps suit shot changes, which
  `find_cut_points` finds. An omitted `x` or `y` stays as it was.
- The subject is not found automatically. Look at the video with
  `preview_frames` to choose the points.
- The view stays inside the picture, so close to an edge the point is not in
  the middle.
- A 9:16 crop of a 16:9 video keeps about a third of its width. It is enlarged
  to the chosen `resolution`, which cannot add detail.
- Add titles and captions afterwards, so that they fit the new shape.

**Returns:** the shared render result (see Conventions) plus `mode`, `width`,
and `height`.

**Errors:** no picture; values out of range; points out of order or after the
end; a focus with mode `blur`; output name invalid or already exists; FFmpeg
failure.

### `stabilize_video`

Smooth out camera shake, for example in handheld footage. The picture is
zoomed in slightly to hide the moving edges.

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `input` | string | *(required)* | Must live under `input/footage/`, `input/resources/<category>/`, or `output/`. |
| `smoothness` | number | `1` | How slowly the camera may still move, in seconds (0.1–5). Higher is steadier, but follows quick pans less well. |
| `max_zoom` | number | `18` | Limit on the zoom, in percent (1–50). Strong shake needs more. |
| `output_name` | string | `<stem>_stabilized.mp4` | Optional; bare filename in `output/`. |

- Compare `shake_before` with `shake_after`. When something close to the lens
  or moving fills the frame, stabilizing may not help; keep the original then.
- Blur caused by the shake stays.
- It takes longer than playing the video (much longer in 4K), so trim long
  footage first. Add captions and other effects afterwards.
- An odd width or height is trimmed by one pixel.

**Returns:** the shared render result (see Conventions) plus `smoothness`,
`max_zoom`, `shake_before`, and `shake_after`: how far the picture
typically is from a smooth path (the average over half a second), in percent of
its width. A steady pan counts as zero.

**Errors:** no picture; values out of range; an FFmpeg build without the
vid.stab filters; output name invalid or already exists; FFmpeg failure.

---

## Asset Registry

Persistent provenance registry (D-018) stored as a single JSON document at
`.registry/assets.json` (atomic writes, process lock, corrupt-file tolerance —
see `src/video_editor/asset_registry.py`). The registry is **advisory**: no
media tool depends on it. Path arguments are project-relative POSIX strings
resolved through `project.resolve_chain_input`, which accepts footage,
resources, and previous renders under `output/` with the same containment rules
as input resolution (traversal and junction escapes rejected).

### `register_asset`

Record a footage, resource, or output file in the registry, optionally linking
it to the assets it was derived from (lineage sources).

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `path` | string | *(required)* | Must exist and resolve inside `input/footage/`, `input/resources/<category>/`, or `output/`. |
| `sources` | list[string] | *(none)* | Assets this file was derived from. Each must exist and resolve inside the same asset roots; an asset cannot list itself as a source; duplicates are deduplicated. |
| `notes` | string | `""` | Free-form notes stored with the entry. |

**Returns:** the entry `{path, kind, version, status, sources, tool, notes,
renamed_from, registered_at, updated_at}` — `kind` is `input` or `output`;
`version` starts at 1 and bumps when a path is re-registered; `status` starts
as `ok`; `tool` records which tool produced the file when registered through a
render; `renamed_from` holds the previous path when a file was renamed.

**Errors:** path-safety violations; path or a source does not exist; asset
lists itself as a source; registry write failure.

### `list_assets`

List registry entries sorted by path.

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `kind` | string | *(none)* | `input` or `output`. |
| `status` | string | *(none)* | One of `ok`, `missing`, `renamed`, `deleted` (live status). |

**Returns:** `{count, assets}` where `assets` holds the entries described above.

**Errors:** invalid `kind` or `status`.

### `get_asset_info`

Return the registry entry for one asset path, including its live status (an
`ok` entry whose file was removed externally reports `missing`).

| Param | Type | Notes |
| --- | --- | --- |
| `path` | string | Project-relative path; need not exist — the live status reflects that. |

**Returns:** the entry dict described above.

**Errors:** path is not registered; path does not resolve inside the project
asset roots.

### `get_asset_history`

Walk the lineage chain of a registered asset: the entry itself followed by its
registered sources, transitively (breadth-first, cycle-safe). Sources that are
not registered appear as stubs with `registered: false`.

| Param | Type | Notes |
| --- | --- | --- |
| `path` | string | Project-relative path of a registered asset. |

**Returns:** `{path, chain}` where `chain` is a list of
`{path, registered, status, ...}` entries.

**Errors:** path is not registered.

---

## Timeline

Timeline projects (M5.1..M5.2, D-020..D-022) are persistent clip sequences
stored as JSON under `projects/<name>.json`. A project has tracks — new
projects start with `track_1` (video) and `track_2` (audio) — and clips are
placed on a track at a frame range. Clips store a path reference, a
placement, and a probe snapshot; media files are never moved or copied.
Builds validate the document first, render selected clips into `output/`,
and record a build entry in the project; renders are never overwritten
(D-003). Timeline errors surface as tool errors (D-004).

**Time units (D-027).** Two frame clocks are used, and they are not
interchangeable:

| Field | Unit |
| --- | --- |
| `start_frame` | Timeline frames, at the project `fps` (default 25) |
| `source_in_frame` | The source video's own frames; inclusive |
| `source_out_frame` | The source video's own frames; exclusive, `null` = source end |

- A clip occupies `[start_frame, start_frame + length)` with
  `length = ceil(source seconds * project fps)`, so 100 frames of 50 fps
  footage take 50 timeline frames at 25 fps, and a non-empty clip never takes
  less than one. Clips on a track may touch but not overlap, except
  for a transition (`set_timeline_transition`).
- The source end is an estimate, `round(duration_seconds * source fps)`, not a
  decoded frame count. It can be off for variable-frame-rate files or files
  whose audio outlasts the video.
- `fps_rational` in a clip's probe snapshot (e.g. `"30000/1001"`) is the exact
  source rate and is preferred over the rounded `fps`. Clips added before
  D-027 lack it and use `fps`.
- Audio-only clips are placed by duration and cannot take a source trim: they
  have no video frames to count. Audio/video files on an audio track are
  trimmed in their video frames.
- Placements stored before D-027 are kept exactly as they are, so older
  projects can show gaps or fail validation with overlaps. Correct them with
  `update_timeline_clip`.
- Still images (such as PNG, JPEG, WebP) last `duration_frames` timeline frames
  and take no source trim.
- `render_composite` honours `start_frame`, gaps, parallel tracks, layouts, and
  transitions.
  `build_timeline` ignores them and concatenates the selected clips.

### `create_timeline_project`

Start a timeline project under `projects/` (a JSON plan, not a copy of the
media). New projects start with two default tracks: `track_1` (video) and
`track_2` (audio). Fails if the project already exists — existing projects
are never overwritten.

| Param | Type | Notes |
| --- | --- | --- |
| `name` | string | Project name; the plan is stored at `projects/<name>.json`. Fails if the project already exists. |

**Returns:** `{project, created_at, project_file, tracks}` — `project_file`
is the project-relative POSIX path of the plan; `tracks` are the default
tracks.

**Errors:** project already exists; invalid name.

### `add_timeline_clip`

Place a clip in a timeline project. The path may be footage, a resource, or a
previous render under `output/` (D-020). The file is referenced, not copied;
the same file may be added twice (a track is a sequence, not a set).
Placement (D-022): `track` picks the target track (default: the first video
track); `start_frame` defaults to the first free frame on that track;
`source_in_frame`/`source_out_frame` trim the source (out defaults to the
end); `volume` is playback volume (default 1.0). Clips on a video track must
contain exactly one video stream; audio-only media belongs on an audio track
(e.g. `track='track_2'`). Overlapping placements on the same track are
rejected; placement is validated before anything is written.

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `name` | string | *(required)* | Project name. |
| `path` | string | *(required)* | Clip media path (footage, resource, or output render). |
| `label` | string | *(none)* | Optional human-readable label. |
| `track` | string | *(first video track)* | Target track id; must exist. |
| `start_frame` | integer | *(first free frame on the track)* | Placement start on the track, in timeline frames. |
| `source_in_frame` | integer | *(0)* | First source video frame to use (inclusive). |
| `source_out_frame` | integer | *(end of source)* | End of the source segment, in source video frames (exclusive). |
| `duration_frames` | integer | *(five seconds)* | Only for a still image: how long it shows, in timeline frames. |
| `volume` | number | *(1.0)* | Playback volume. |

For a 2 s source at 25 fps the bound is 50: `source_out_frame` may be at most
50 and `source_in_frame` at most 49. Values past it are rejected with a "beyond
the clip's duration" error, as is any trim when the source fps or duration is
unknown.

**Returns:** `{project, clip, clip_count}` — `clip` is the stored clip record
with an id, the path, placement, and a probe snapshot.

**Errors:** project not found; path-safety violations; file not found;
unknown track; project has no video track; video track requires exactly one
video stream (audio-only media: use an audio track); audio track requires at
least one audio stream; invalid frame range; overlapping placement; cannot
compute a default `start_frame` (pass it explicitly when a clip's duration
is unknown); source trim outside the clip's duration, or on audio-only media.

### `update_timeline_clip`

Change the placement of a clip. Every parameter is optional; omitted
parameters are left unchanged. `track` moves the clip to another track (video
clips need a video track, audio clips an audio track); `start_frame`,
`source_in_frame`, `source_out_frame`, and `volume` adjust placement and
playback; an empty `label` clears the label. The candidate placement is
validated before anything is written, so a change that would overlap another
clip or break track compatibility fails and leaves the document untouched
(D-022).

| Param | Type | Notes |
| --- | --- | --- |
| `name` | string | Project name. |
| `clip_id` | string | Clip to update (e.g. `clip_1`). |
| `track` | string | New track id; must exist and match the clip's media type. |
| `start_frame` | integer | New placement start on the track, in timeline frames. |
| `source_in_frame` | integer | New first source video frame (inclusive). |
| `duration_frames` | integer | How long a still image shows, in timeline frames. |
| `source_out_frame` | integer | New end of the source segment, in source video frames (exclusive). `null` leaves it unchanged; to clear a stored end, remove and re-add the clip. |
| `volume` | number | New playback volume. |
| `label` | string | New label; an empty string clears it. |

**Returns:** `{project, clip, clip_count}` — the updated clip record.

**Errors:** project not found; unknown clip id; validation failure (document
unchanged).
A source trim outside the clip's duration is a validation failure too.

Swapping two adjacent clips on a track has no dedicated tool (M5.2 pattern):
each candidate placement is validated against the other clips, so a swap is
three steps — move one clip to a free slot, move the second clip into the
first's vacated slot, then move the first clip into the second's old slot,
using three `update_timeline_clip` calls.

### `remove_timeline_clip`

Remove a clip from a timeline project. The clip id is retired and never reused
(D-021); media files and earlier builds are untouched (D-019).

| Param | Type | Notes |
| --- | --- | --- |
| `name` | string | Project name. |
| `clip_id` | string | Clip to remove. |

**Returns:** `{project, clip_id, removed, clip, clip_count}` — the removed
clip record.

**Errors:** project not found; unknown clip id.

### `set_timeline_clip_layout`

Place a clip in part of the frame, for picture-in-picture, a split screen, or a
logo. `render_composite` renders it; `build_timeline` shows every clip in the
full frame, and says so in `validation_warnings`.

- Sizes are fractions of the frame, so they do not depend on the resolution.
- Clips on later video tracks are drawn on top. Around a placed clip, and
  through transparent parts of an image, the tracks below are visible.
- Settings you leave out stay as they are. `reset` first goes back to the full
  frame.
- A clip always stays inside the frame; where needed it is moved or made smaller.
- In a transition between two clips in exactly the same place, a wipe or slide
  stays inside that place. Otherwise it crosses the whole frame.

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `name` | string | *(required)* | Project name. |
| `clip_id` | string | *(required)* | A clip on a video track. |
| `position` | string | `center` | `top-left`, `top`, `top-right`, `left`, `center`, `right`, `bottom-left`, `bottom`, or `bottom-right`. |
| `x`, `y` | number | *(none)* | Left and top edge, 0-1; together, instead of `position`. |
| `width` | number | `1` | 0.01-1. `0.3` when a clip without a layout goes to a corner. |
| `height` | number | *(none)* | 0.01-1. Without it, the clip keeps its shape. |
| `margin` | number | `0` | Space to the edges of the frame, as a fraction of its width, 0-0.4. `0.02` when a clip without a layout goes to a corner. |
| `fit` | string | `contain` | With a `height`: `contain` shows the whole clip, `cover` fills the box and crops. |
| `opacity` | number | `1` | 0 (invisible) to 1. |
| `reset` | boolean | `false` | Remove the stored layout first. |

Split screen: on two video tracks, `position` `left` and `right`, both with
`width` 0.5, `height` 1, and `fit` `cover`.

**Returns:** `{project, clip}`: the updated clip, with its `layout`.

**Errors:** project not found; unknown clip id; clip on an audio track; no
settings; a setting out of range. The project is then left unchanged.

### `set_timeline_title`

Add a title to a project, or change one: text on top of all clips, rendered by
`render_composite`.

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `name` | string | *(required)* | Project name. |
| `text` | string | *(required for a new title)* | Up to 200 characters. A line break starts a new line. |
| `title_id` | string | *(a new title)* | Change this title; omitted settings stay as they are. |
| `subtitle` | string | none | Smaller text below it. An empty string removes it. |
| `start_frame` | integer | `0` | In timeline frames. |
| `duration_frames` | integer | four seconds | In timeline frames. |
| `style` | string | `title` | `title`: large, in the centre, with a soft shadow. `lower_third`: smaller, in a dark box at the bottom left, sliding in. |
| `position` | string | from the style | `top-left`, `top`, `top-right`, `left`, `center`, `right`, `bottom-left`, `bottom`, `bottom-right`. |
| `size` | number | `0.12` / `0.06` | Font size as a fraction of the shorter side of the frame (0.02–0.5). |
| `color` | string | `white` | `#RRGGBB`, `#RRGGBBAA` or a name. |
| `background` | string | `none` / `#000000B0` | Colour of the box; `none` gives a soft shadow instead. |
| `font` | string | Arial or the closest font | A font name or file. |
| `animation` | string | `fade` / `slide` | How it appears: `fade`, `slide` (from the left) or `none`. |

- Text is wrapped, and made smaller where needed, to stay inside the frame.
- Letters that the font does not have, such as Japanese in Arial, show as empty
  boxes. Pass a `font` that has them.
- A title over a part without clips is shown on black, and one after the last
  clip makes the video longer. So a title card needs no clip: start the first
  clip later. A project still needs at least one clip.
- Titles stay where they are when clips move, for example after
  `set_timeline_transition`.
- When `render_composite` gets `clip_ids`, titles after the last of those clips
  are left out.

**Returns:** `project` and the stored `title`, with only the settings given.

**Errors:** unknown project or title; missing or too long text; invalid values;
font not found.

### `remove_timeline_title`

Remove a title from a project. Its id is never reused.

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `name` | string | *(required)* | Project name. |
| `title_id` | string | *(required)* | For example `title_1`. |

**Returns:** `project`, `title_id`, `removed`, and the removed `title`.

**Errors:** unknown project or title.

### `set_timeline_transition`

Blend a clip into the clip before it on the same track. `render_composite`
renders the transition; `build_timeline` does not, and says so in
`validation_warnings`.

- The two clips must touch. They then overlap for `duration_frames`, so the clip
  and every later clip on that track move earlier. Clips on other tracks stay
  where they are.
- The sound of the two clips crossfades over the same frames.
- Call it again to change the transition. `none` removes it and moves the clips
  back.
- A change to a clip that would break its transition is refused; remove the
  transition first. Removing the first of the two clips drops the transition.
- With `clip_ids` in `render_composite`, a transition is only rendered when both
  clips are selected.

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `name` | string | *(required)* | Project name. |
| `clip_id` | string | *(required)* | The second of the two clips. |
| `transition` | string | `fade` | `fade`, `dissolve`, `fadeblack`, `fadewhite`, `fadegrays`, `wipe`, `slide`, `smooth`, or `none`. On an audio track only `fade` or `none`. |
| `direction` | string | `left_to_right` | For `wipe`, `slide`, and `smooth`: `left_to_right`, `right_to_left`, `top_to_bottom`, or `bottom_to_top`. |
| `duration_frames` | integer | *(one second)* | Length in timeline frames, at least 2. |

**Returns:** `{project, clip, moved_clips}`: the updated clip, and the `id` and
new `start_frame` of every clip that moved.

**Errors:** project not found; unknown clip id; no clip before it; clips that do
not touch; a transition longer than either clip, or than what another transition
leaves of the first one; unknown transition or direction. The project is then
left unchanged.

### `add_timeline_track`

Add a track to a timeline project. `kind` is `video` or `audio`. New projects
already have `track_1` (video) and `track_2` (audio); add more when parallel
layers are needed. Track ids are never reused (D-021).

| Param | Type | Notes |
| --- | --- | --- |
| `name` | string | Project name. |
| `kind` | string | `video` or `audio`. |
| `label` | string | Optional human-readable label. |

**Returns:** `{project, track, track_count}` — the new track record.

**Errors:** project not found; invalid kind.

### `build_timeline`

Render the clips listed in `clip_ids`, in the given order, into `output/` and
record a build entry in the project. The document is validated first (D-022):
placement errors (overlaps, unknown tracks, bad frame ranges) refuse the build
with a structured error list before FFmpeg is invoked; validation warnings are
advisory and appear as `validation_warnings` in the result. Uses the same join
strategy as `concatenate_videos` (D-013): stream copy when every clip is
codec/resolution/fps compatible, otherwise a normalizing re-encode with silent
audio added to clips that have none. Each selected clip is re-probed at build
time (the stored snapshot is a hint, the file on disk is the truth), so a clip
whose file changed or disappeared fails with a clear message; media existence
is not part of the validation pre-gate, so clips not being built never block
the render.

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `name` | string | *(required)* | Project name. |
| `clip_ids` | list[string] | *(required)* | Clip ids to render, in order; must be non-empty, contain no duplicates, and all belong to the project (M5.4). |
| `output_name` | string | *(none)* | Bare filename under `output/`; defaults to `<project>_timeline.mp4`. Never overwritten. |

**Returns:** the shared render result (see Conventions) plus `project`,
`method` (`"copy"` or `"re-encode"`), `clip_ids`, `clips` (per-clip summaries,
each including `requested_duration_seconds` — the expected contribution of the
clip in seconds, `null` when the source duration could not be probed),
`validation_warnings` (when validation produced warnings), and `build_id`. If
the render succeeds but recording the build entry fails, `build_warning` is set
instead (advisory principle, D-019).

**Errors:** project not found; empty `clip_ids`; document validation failure
(structured error list); unknown clip id; clip file missing or with multiple
video streams; output name invalid or already exists; FFmpeg failure.
`clip_ids` containing duplicates is rejected before any validation (M5.4);
a selected clip whose source trim no longer fits the freshly probed file fails
with that clip's id before anything is rendered (D-027).

### `render_composite`

Render a project as layers: every selected clip appears at its `start_frame`,
clips on different video tracks can overlap, and all audio is mixed. Use
`build_timeline` instead to simply join clips one after another.

- **Picture:** clips are drawn on a black canvas, so gaps are black. Later
  video tracks cover earlier ones. The canvas has the size of the first clip on
  the lowest video track in use; other clips are scaled to fit and centred,
  and their black bars also cover the layers below.
- **Layouts:** clips placed with `set_timeline_clip_layout`, and still images,
  have no black bars; the layers below show around them. A still image only
  decides the canvas size when there are no videos.
- **Transitions:** clips joined with `set_timeline_transition` blend into each
  other.
- **Titles:** text from `set_timeline_title` is drawn on top of all clips.
- **Sound:** the audio of every selected clip is mixed at the clip's `volume`,
  including the sound of video clips. Where nothing plays, the output is
  silent; it always has an audio track.
- **Length:** up to the end of the last selected clip, or of the last title when
  all clips are rendered, at the project's `fps`.
- Always re-encoded (libx264 CRF 18 + AAC 192k). Each clip is probed again at
  render time, and the render is recorded in the project's build history.
- **Previews:** `preview: true` is several times faster. Clips, titles,
  transitions, sound, length and `fps` are the same, but the shorter side is at
  most 360 pixels and the picture is rougher. Previews are named
  `<project>_preview1.mp4`, 2, 3 and so on, and are left out of the build
  history. Remove them with `delete_output`.

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `name` | string | *(required)* | Project name. |
| `clip_ids` | list[string] | *(all clips)* | Clips to render; must be non-empty and contain no duplicates. Order does not matter: tracks and `start_frame` decide the layering. |
| `output_name` | string | *(none)* | Bare filename under `output/`; defaults to `<project>_composite.mp4`. Never overwritten. |
| `preview` | boolean | `false` | Make a small, rough version to check the edit (see below). |

**Returns:** the shared render result (see Conventions) plus `project`,
`method` (`"composite"`), `clip_ids`, `plan` (`fps`, `output_width`,
`output_height`, `sample_rate_hz`, `total_frames`, `duration_seconds`,
`video_layers` from bottom to top, `audio_input_count`), `validation_warnings`
(when there are any), and `build_id`, or `build_warning` if recording the
build failed.

**Errors:** project not found or without clips; empty or duplicate `clip_ids`;
unknown clip id; document validation failure, such as overlapping clips on one
track; no selected clip on a video track; a clip without the stream its track
needs; clip file missing; a source trim beyond the end of the file; output name
invalid or already exists; FFmpeg failure.

### `list_timeline_projects`

List every timeline project under `projects/` with clip/build counts. Corrupt
project documents are reported per-entry instead of breaking the listing.

**Returns:** `{projects, count}`.

### `get_timeline_project`

Return the full JSON document of a project: tracks (D-022), clips with
placement and probe snapshots, and build history.

| Param | Type | Notes |
| --- | --- | --- |
| `name` | string | Project name. |

**Returns:** the project document.

**Errors:** project not found.

### `delete_timeline_project`

Delete the JSON plan of a project. Renders already produced live in `output/`
and are kept (D-021); only the project document is removed.

| Param | Type | Notes |
| --- | --- | --- |
| `name` | string | Project name. |

**Returns:** `{project, deleted, clips_removed, builds_removed, note}` — `note`
reads `"renders in output/ are kept"`.

**Errors:** project not found.

---

## Conventions

- All paths in parameters are **relative to the project root** unless they are
  absolute paths inside the root; anything else is rejected (D-005). Input
  paths must live under `input/footage/`, `input/resources/<category>/`, or
  `output/` (previous renders chain in as inputs, D-020); output names must
  be bare filenames inside
  `output/` (no separators, traversal, or drive letters), and renders are never
  overwritten (D-003).
- Durations are seconds (float). Default output names are deterministic —
  `<stem>_trimmed.mp4`, `<first stem>_concat.mp4`, `<stem>_thumb.png`,
  `<stem>_preview.png`, `<stem>_color.mp4`, `<stem>_volume.mp4`,
  `<stem>_fade.mp4`, `<stem>_scaled.mp4`, `<stem>_cropped.mp4`,
  `<stem>_blurred.mp4`, `<stem>_sharpened.mp4`, `<stem>_combined.mp4`,
  `<stem>_captions.mp4`, `<stem>_composed.mp4`, `<stem>_overlay.mp4`,
  `<project>_timeline.mp4` — with no timestamps (D-015).
- Tool errors carry a short human-readable message; the server log carries the
  FFmpeg stderr tail for diagnosis.
- **Shared probe summary (D-014).** `get_media_info` and `get_output_info`
  return the same typed summary built by `src/video_editor/media/probe.py`:
  - `format`: `{container, duration_seconds, size_bytes, bit_rate_bps}`
  - `video`: ordered list of `{index, codec, width, height, fps, fps_rational, pix_fmt}`
  - `audio`: ordered list of `{index, codec, channels, sample_rate_hz}`
  - `other_streams`: count of non A/V streams

  Numeric fields are `null` when ffprobe does not report them.
- **Shared output inventory (D-017).** `get_project_status` and
  `list_output_files` share `src/video_editor/tools/common.py::output_inventory`:
  files under `output/` as `{path, size_bytes, modified_at}` sorted by path,
  skipping VCS `.gitkeep` placeholders so the inventory reflects real renders.
- **Shared render result.** Every rendering tool returns the shape built by
  `src/video_editor/tools/common.py::_render_result`:
  `{input, output, output_size_bytes, output_duration_seconds?}` —
  `output_duration_seconds` is present only when the rendered file probes
  cleanly. Tool-specific keys are added on top of it.
  Also, when the rendered file probes cleanly (M5.4): `output_fps` (first
  video stream's frame rate) and `output_sample_rate_hz` (first audio
  stream's sample rate), each present only when ffprobe reports it.
- **Timeouts.** ffprobe calls use the 60 s default (`run_ffprobe`); every tool
  render goes through `_run_ffmpeg_or_raise` with `EDIT_TIMEOUT = 600 s`.
