# Changelog

All notable changes to this project are documented in this file.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versioning follows semantic versioning once the first release is cut.

## [Unreleased]

### Added

- **Install with one command:** SyntFrame is now a package with the command
  `syntframe`, which `uvx` can run straight from GitHub. It keeps its files in
  `~/SyntFrame`, or in the folder given with `--project` or
  `VIDEO_EDITOR_PROJECT`. A checkout with `run_server.py` works as before. New
  tests: `tests/test_project_folder.py`.
- When FFmpeg is missing, the error says how to install it on the user's system.
  The README has the same commands.
- **`syntframe --install-ffmpeg`:** downloads a fixed FFmpeg build for Windows or
  Linux, checks it, and keeps it for SyntFrame only. Nothing is downloaded
  unless someone runs it. New tests: `tests/test_ffmpeg_install.py`.
- Project scaffolding under `video-editor/`: input/output trees, `src/`,
  `tests/`, `docs/`, progress-tracking files, `requirements.txt`.
- Documentation: `README.md`, `docs/ARCHITECTURE.md`, `docs/MCP_TOOLS.md`,
  `docs/USAGE.md`, `PROJECT_STATUS.md`, `DECISIONS.md`, `TODO.md`.
- **M2 — MCP server:** `run_server.py` bootstrap (stdio default, `--http`
  test flag), `src/video_editor/` package (`server.py` with `MCPServer` +
  startup self-check, `project.py` path containment, `config.py` FFmpeg
  discovery with `VIDEO_EDITOR_FFMPEG`/`VIDEO_EDITOR_FFPROBE` overrides,
  `media/ffmpeg.py` argv subprocess wrapper), `.gitignore`, and test suites
  `tests/test_path_safety.py`, `tests/test_config_ffmpeg.py`,
  `tests/smoke_http_server.py`.
- **M3 — inspection tools:** `src/video_editor/tools/` package with
  `inspection.py` exposing three read-only MCP tools registered from
  `create_server()` — `list_input_files(category?)` (recursive footage +
  resource inventory), `get_media_info(path)` (ffprobe-based typed summary
  with path containment), `get_project_status()` (live server/directory/
  toolchain/input/output state). Anticipated failures return actionable
  `is_error` messages (D-011). New tests: `tests/test_inspection_tools.py`.
- **Effects tools:** `extract_thumbnail`, `apply_color`, `set_volume`,
  `fade`, `scale_video` (`src/video_editor/tools/effects.py`), plus
  `combine_effects(input, effects[])` — several effects on one input in a
  single render; `color`/`fade`/`scale`/`volume` objects are joined into one
  FFmpeg filtergraph, applied in order.
- **Output management tools:** `delete_output(name)` (permanent deletion of
  one file in `output/`) and `rename_output(name, new_name)` (same-directory
  rename; refuses an existing target, consistent with D-003). Both go through
  `project.resolve_output_name` (bare filename, containment). New tests:
  `tests/test_output_management.py`. Server tool count is now 15.

- **Blur and sharpen effect tools:** `apply_blur(input, sigma?, output_name?)`
  (Gaussian blur, FFmpeg `gblur`; sigma > 0 and <= 100, default 5) and
  `apply_sharpen(input, amount?, output_name?)` (unsharp mask, FFmpeg
  `unsharp`; fixed 5x5 luma kernel, amount > 0 and <= 5, default 1.0). Both
  also work inside `combine_effects` as `blur`/`sharpen` spec objects.
  Server tool count is now 17.
- **Captions tool:** `add_captions(input, captions[], output_name?)` burns
  per-caption subtitles into one render (FFmpeg `drawtext`, one filter per
  caption timed with `enable='between(t,...)'`). Each caption object:
  required `text`, `start`, `end` (seconds; `end` clamps to the probed
  duration, a caption starting past the end is an error); optional `font`
  (installed font name or font file path — resolved against the Windows
  Fonts directory via a friendly alias table), `size` (px, 1–1000), `color`,
  `outline_width` (0–20), `outline_color`, `box_color` (background box), and
  `align` (top/center/bottom). Caption text is written to temporary
  `textfile`s so quotes, colons, commas, and unicode never touch filtergraph
  escaping. The `effects` key is reserved for a future per-caption effect
  release and is rejected today. New tests: `tests/test_captions.py`. Server
  tool count is now 18.
- **Resource-library expansion:** new `input/resources/music/` and
  `input/resources/sound_effects/` categories (media files gitignored),
  feeding the composition tool below.
- **Media-composition tool:** `compose_media(input, music?, sound_effects?,
  images?, output_name?)` layers resource-library media onto footage in a
  single FFmpeg render (one re-encode). `music`: `{file, mode?, volume?,
  start?}` — one background track, `mix` (default) over the existing audio or
  `replace` for it, looped to cover the full duration, volume 0–2 (default
  0.5 mix / 1.0 replace), optional `start` offset. `sound_effects`: a list of
  `{file, start, volume?}` clips layered additively on top of the audio via
  `adelay`. `images`: a list of `{file, start, end?, mode?, position?,
  width_pct?}` stills — `full` cover-crops to the frame, `embed` (default)
  draws a picture-in-picture box (`position` corner/center, `width_pct`
  5–100 of frame width, default 30) timed with `enable='between(t,...)'`. At
  least one section is required; resource files resolve through the same
  input containment rules (D-005) and are validated by probe (audio/image
  streams required). New tests: `tests/test_compose_media.py`. Server tool
  count is now 19.
- **Crop and preview tools:** `crop_video(input, x, y, width, height,
   scale_width?, scale_height?, output_name?)` crops a rectangular region
   out of a clip and re-encodes it (libx264 CRF 18 + AAC 192k, audio
   preserved). Offsets must be whole numbers >= 0 and the box must fit
   inside the probed source frame; the optional `scale_width`/`scale_height`
   rescale the crop (a missing dimension keeps the cropped aspect ratio and
   is forced even). `preview_frames(input, timestamps[], tile_width?,
   columns?, output_name?)` extracts one frame per timestamp and tiles them
   into a single contact-sheet PNG via one `xstack` graph — no video
   re-encode. Timestamps must be finite and >= 0, values at or past the end
   are clamped to the last frame; tiles are scaled to `tile_width` px
   (default 480, >= 2) keeping the source aspect ratio and arranged
   `columns` per row (default: up to 4). Both default to
   `<input stem>_cropped.mp4` / `<input stem>_preview.png` and refuse
    overwrite (D-003). New tests: `tests/test_crop_preview.py`. Server tool
    count is now 21.

- **Asset registry tools (D-018):** `src/video_editor/asset_registry.py`
  keeps a persistent provenance registry in `.registry/assets.json`
  (atomic writes, process lock, corrupt-file tolerance) and
  `src/video_editor/tools/registry.py` registers four tools —
  `register_asset(path, sources?, notes?)` (record a file with lineage
  sources; re-registering bumps the version; self-sources rejected),
  `list_assets(kind?, status?)` (filter by `input`/`output` and live
  status `ok`/`missing`/`renamed`/`deleted`), `get_asset_info(path)`
  (single entry with live status), and `get_asset_history(path)`
  (transitive lineage chain, BFS + cycle-safe; unregistered sources are
  reported as stubs). Paths are project-relative POSIX strings resolved
  through the same asset roots as inputs, so previous renders under
  `output/` can be chained. The registry is advisory — no media tool
  depends on it. New tests: `tests/test_asset_registry.py`. Server tool
  count is now 26.
- **Timeline tools (M5.1):** `src/video_editor/timeline.py` stores project
  plans as JSON under `projects/<name>.json` and
  `src/video_editor/tools/timeline.py` registers six tools —
  `create_timeline_project(name)`, `add_timeline_clip(name, path, label?)`
  (clips are path references with probe snapshots; media is never moved or
  copied; the same file may be added twice), `build_timeline(name,
  clip_ids[], output_name?)` (renders through the D-013 join strategy —
  stream copy when compatible, else a normalizing re-encode with silent
  audio added; clips are re-probed at build time per D-021; a
  post-render project-record failure is reported as `build_warning` and
  never fails the tool per D-019), `list_timeline_projects()`,
  `get_timeline_project(name)`, and `delete_timeline_project(name)`
  (renders in `output/` are kept). Default output name is
  `<project>_timeline.mp4`; renders never overwrite (D-003). New tests:
  `tests/test_timeline.py`. Server tool count is now 32.
- **Timeline placement (M5.2):** tracks and frame placement land in the
  timeline model (D-022): `create_timeline_project` starts projects with two
  default tracks (`track_1` video, `track_2` audio); `add_timeline_clip`
  places clips on a track at a frame range with source trim and playback
  volume (`track`, `start_frame`, `source_in_frame`/`source_out_frame`,
  `volume`); `update_timeline_clip` edits placement with validation before
  anything is written; `remove_timeline_clip` drops a clip and retires its
  id (D-021); `add_timeline_track` adds video or audio layers.
  `build_timeline` validates the document first: structural placement errors
  refuse the build with a structured error list, warnings surface as
  `validation_warnings`. Version-1 project documents migrate to the v2
  format automatically on load (clips placed back to back on the default
  video track). Dedicated test coverage for the three new tools is pending,
  as is an M5.2 verification run. Server tool count is now 35.
- **Video-on-video overlay (D-024):** `overlay_video(background, overlay,
   position?, width?, scale?, margin?, start_time?, duration?, audio_mode?,
   output_name?)` in `tools/overlay_video.py` composites one video on top of
   another as picture-in-picture in a single FFmpeg render (one re-encode) —
   the facecam case `compose_media`'s image embed mode cannot cover (stills
   only). The overlay is trimmed to a window, scaled to `width` (pixels,
   >= 2) or `scale` (0 < scale <= 1, fraction of the background width;
   default: 30%) with aspect ratio preserved, placed at `position`
   (`top-left` / `top-right` (default) / `bottom-left` / `bottom-right` /
   `center`) with a `margin` gap in pixels (default 24), shown from
   `start_time` (default 0) for `duration` seconds (default: the rest of the
   overlay clip), clamped to the background's probed duration; an `fps`
   conversion is inserted when the two clips' frame rates differ.
   `audio_mode`: `background` (default) keeps the background's audio, `mix`
   blends both tracks (the overlay's delayed to its entry time), `overlay`
   keeps only the overlay's track (requires an audio stream), `none` drops
   audio. Inputs resolve under `input/` or earlier `output/` renders (D-005,
   D-020); default output is `<background stem>_overlay.mp4`; refuses to
   overwrite (D-003). New tests: `tests/test_overlay_video.py` (filter-graph
   shape for every position/sizing/timing/audio mode, fps filter, full error
   surface, input immutability). Server tool count is now 36.
- **Extended effects (D-025):** eight new render effects in
   `src/video_editor/tools/effects.py`, registered between `apply_sharpen`
   and `combine_effects`:
   - `set_speed(input, factor, output_name?)` — 0.1 <= factor <= 10;
     `factor` ≈ 1.0 is a no-op passthrough, else `setpts=PTS/<factor>` plus
     an `atempo` chain (<= 2.0 per stage) when the input has audio.
   - `rotate_video(input, angle, output_name?)` — angle one of 90/180/270 →
     FFmpeg `transpose` (90 → `transpose=1`, 270 → `transpose=3`, 180 →
     `transpose=2,transpose=2`).
   - `flip_video(input, horizontal?, vertical?, output_name?)` — `hflip` /
     `vflip`; at least one direction required.
   - `letterbox_video(input, width?, height?, output_name?)` — adds black
     bars only (target must be >= source frame); a missing dimension is
     derived from the source aspect (even-rounded); centered `pad`.
   - `apply_vignette(input, angle?, output_name?)` —
     `vignette=angle=<a>`, 0 < a <= pi (default pi/5).
   - `apply_color_temperature(input, temperature?, output_name?)` —
     `colortemperature=temperature=<K>`, 1000 <= K <= 40000 (default 6500).
   - `normalize_loudness(input, output_name?)` — `-af loudnorm -c:v copy`;
     refused for inputs without an audio track.
   - `add_echo(input, in_delay_ms?, decay?, out_delay_ms?, out_decay?,
     output_name?)` — `aecho=delays='<in>,<out>':decays='<in>,<out>'`
     (named-option API; delays 1–10000 ms integers, decays (0, 1]);
     `-c:v copy` + AAC 192k; needs an audio track.
    All eight also work inside `combine_effects` as `speed` / `rotate` /
    `flip` / `letterbox` / `vignette` / `colortemperature` / `loudnorm` /
    `echo` spec objects (14 types total); unknown types are rejected with the
    full list. `combine_effects` stream-copies the video when no video filter
    applies and raises `effects[i] (<kind>) needs an audio stream` for
    `loudnorm` / `echo` / `volume` on audio-less inputs. New tests:
    `tests/test_new_effects.py` — **80/80 passed**; full suite re-run green:
    **323 passed + 1 skipped**. Server tool count is now 44.
 - **`combine_effects` spec-type alias:** `color_temperature` (the spelling
    matching the standalone `apply_color_temperature` tool) is now accepted
     as an alias of the canonical `colortemperature` spec type via
     `_EFFECT_ALIASES`; spec types are normalized case-insensitively and
     `effects_applied` always records the canonical name, so both spellings
     produce the identical `colortemperature=temperature=<K>` filter.
 - **Extended effects (D-026):** five more render effects in
    `src/video_editor/tools/effects.py`, registered between `add_echo`
    and `combine_effects`:
    - `apply_film_grain(input, strength?, temporal?, output_name?)` —
      `noise=alls=<strength>:allf=t|u`; strength 1–100 (default 10),
      temporal boolean (default true → per-frame animation `t`, else
      static `u`).
    - `apply_tint(input, hue?, saturation?, lightness?, output_name?)` —
      `colorize=hue=<h>:saturation=<s>:lightness=<l>` (hue 0–360 default
      20, saturation 0–1 default 1, lightness 0–1 default 0.5); requires
      FFmpeg >= 5.1 for the `colorize` filter.
    - `apply_gamma(input, gamma?, red?, green?, blue?, output_name?)` —
      gamma via `lutyuv` expression lookups with the gamma filter's
      semantics (`out = in^gamma`; the pinned FFmpeg build has no `gamma`
      filter):
      `lutyuv=y='255*pow(val/255,<r>)':u='255*pow(val/255,<g>)':v='255*pow(val/255,<b>)'`;
      base gamma 0.1–9.99 (default 1, neutral) with per-channel overrides
      defaulting to the base.
    - `apply_pixelate(input, factor?, output_name?)` — factor integer
      2–64 (default 16); two-stage `scale` downscale to
      `max(2, dim/factor)` with `flags=neighbor`, then upscale back;
      requires a video stream.
    - `reverse_video(input, output_name?)` — `-vf reverse`; when the input
      has an audio track, `-af areverse` is appended; requires a video
      stream. The `reverse` filter buffers the whole clip in memory — keep
      inputs modest.
     All five also work inside `combine_effects` as `grain` / `tint` /
     `gamma` / `pixelate` / `reverse` spec objects (19 types total);
     unknown types are rejected with the full list. `combine_effects`
     rejects `pixelate` and `reverse` on inputs without a video stream and
     reverses the audio (`areverse`) for a `reverse` entry when a track is
     present. New tests: `tests/test_new_effects.py` (extended) — test
     suite written; verification run pending (user-side sandbox
     limitation). Server tool count is now 49.
  - **M5.4 — timeline correctness & frame semantics:** closes the ten M5.3
    feedback issues with additive, backward-compatible changes:
    - `build_timeline`: duplicate ids in `clip_ids` are now rejected with
      `clip_ids must not contain duplicates` before any probing or rendering.
    - `add_timeline_clip` / `update_timeline_clip` / `build_timeline`:
      `source_out_frame` beyond the clip's duration is rejected with
      `…is beyond the clip's duration (N frames at X fps; the last usable
      frame is N)` — checked against a fresh probe on add, the stored
      snapshot on update, and a fresh probe at build time.
    - `build_timeline` results now include per-clip
      `requested_duration_seconds` (trimmed: `out/fps − in/fps` rounded to 6
      decimals; untrimmed: the full probed duration).
    - The shared render result now also reports `output_fps` (video stream 0)
      and `output_sample_rate_hz` (audio stream 0) when ffprobe can find
      them.
    - `scale_video` gains an optional `fps` parameter (float > 0, validated
      before the resolution checks with `fps must be > 0, got …`): the scale
      filter appends `fps=<n>` so the output frame rate is explicit instead
      of source-derived.
     New tests: `tests/test_effects.py` — `test_scale_fps_30`,
     `test_scale_fps_60`, `test_scale_no_fps_keeps_source_rate`,
     `test_scale_fps_zero_rejected`, `test_scale_fps_negative_rejected`;
     `tests/test_timeline.py` — `test_build_rejects_duplicate_clip_ids`,
     `test_add_rejects_out_beyond_duration`, `test_add_out_within_bounds`,
     `test_build_single_trimmed_clip`,
     `test_update_rejects_out_beyond_duration`, `test_update_none_out_is_noop`.
     Suite written; verification run pending (the user runs it locally).
     Server tool count unchanged at 49.

- **Phase 1A — timeline time semantics (D-027):** new `timing.py` separates
  source frames from timeline frames. Probe summaries and new clip snapshots
  carry the exact source rate as `fps_rational`. Audio-only clips with a known
  duration can be appended automatically. New tests:
  `tests/test_timeline_timing.py`.
- **Spotlight tool (D-028):** `spotlight_video` freezes a frame, dims all but
  a circle or rectangle, zooms to that detail and back, and resumes playback,
  in one call and one render. Audio is silent during the freeze and stays in
  sync. New tests: `tests/test_spotlight_video.py`. The documented tool count
  is corrected to 56; it had missed earlier additions.
- **Annotation tool:** `annotate_video` freezes a frame, mutes its colours,
  draws an animated circle or arrow with an optional label, and resumes
  playback, in one call. The freeze logic it shares with `spotlight_video`
  moved to `tools/freeze.py`. New tests: `tests/test_annotate_video.py`.
- **Music ducking:** `compose_media` accepts `music.duck_db`, which lowers the
  music by that many decibels while the video's own audio is active and raises
  it again in pauses. New tests: `tests/test_ducking.py`.
- **Cut points:** `find_cut_points` reports the shot changes and pauses in a
  video or audio file, so an edit can be planned without guessing from preview
  frames. New tests: `tests/test_cut_points.py`. The tool count is now 58.
- **Subtitle files:** `add_captions` accepts an `.srt` file as `subtitle_file`,
  with one optional `subtitle_style` for all its lines. `get_media_info` now
  reports the `rotation` of video that is stored sideways. New tests:
  `tests/test_subtitles.py`.
- **Noise reduction:** `reduce_noise` removes steady noise such as hiss and hum
  from a video or audio file, using a pause in the recording to learn the
  noise. New tests: `tests/test_noise.py`. The tool count is now 59.
- **Stabilization:** `stabilize_video` smooths out camera shake and reports the
  shake before and after. New tests: `tests/test_stabilize.py`. The tool count
  is now 60.
- **LUT color grading:** `apply_lut` applies the look of a `.cube` file, with
  adjustable strength. `get_media_info` now reports `color_space` when the file
  states it. New tests: `tests/test_lut.py`. The tool count is now 61.
- **Green screen:** `replace_background` replaces a green or blue screen with an
  image or video, keeping hair and soft edges. New tests:
  `tests/test_green_screen.py`. The tool count is now 62.
- **Timeline transitions:** `set_timeline_transition` blends a clip into the next
  one on its track, with the same transitions as `wipe_video` and a sound
  crossfade; `render_composite` renders them. Existing projects are unchanged.
  New tests: `tests/test_timeline_transitions.py`. The tool count is now 63.
- **Timeline layouts:** `set_timeline_clip_layout` places a clip in part of the
  frame, with its own size and opacity, for picture-in-picture and split
  screens. Timeline projects also accept still images, such as a logo, with
  `duration_frames`. Clips without a layout render as before. New tests:
  `tests/test_timeline_layout.py`. The tool count is now 64.
- **Removing pauses:** `remove_pauses` cuts the pauses out of speech in one
  call, keeping picture and sound together. New tests:
  `tests/test_remove_pauses.py`. The tool count is now 65.
- **Timeline titles:** `set_timeline_title` and `remove_timeline_title` put text
  on top of a timeline: title cards, name labels and credits, wrapped to fit the
  frame. New tests: `tests/test_timeline_titles.py`. The tool count is now 67.
- **Vertical versions:** `reframe_video` turns a video into another shape, such
  as 9:16 for phones, with a crop that can follow the subject or on a blurred
  background. New tests: `tests/test_reframe_video.py`. The tool count is now 68.
- **Automatic captions:** `create_subtitles` recognises speech and writes an
  `.srt` file for `add_captions`. It needs the optional
  `requirements-speech.txt`. New tests: `tests/test_create_subtitles.py`. The
  tool count is now 69.
- **Word-by-word captions:** `create_subtitles` can write the time of each word
  (`word_times`), and `add_captions` then shows the word being said in another
  color (`highlight_color` in `subtitle_style`). New tests:
  `tests/test_word_captions.py`.
- **Cutting to the beat:** `create_montage` finds the beats of a song and makes a
  montage that changes clip on them. New tests: `tests/test_create_montage.py`.
  The tool count is now 70.
- **Quick previews:** `render_composite` with `preview` makes a small, rough
  version of a timeline several times faster. New tests: `tests/test_preview.py`.

### Fixed
- Upright phone videos, which are stored sideways, keep their shape in
  `render_composite`, `build_timeline`, `concatenate_videos`, `wipe_video`, and
  `apply_pixelate`; `crop_video` and `blur_region` accept their whole area.
  `get_media_info` reports the size as shown. New tests:
  `tests/test_upright_video.py`.
- `reverse_video` and `combine_effects` keep sound that stops before the picture
  in sync when reversing.
- The crossfade of `wipe_video` no longer gets quieter halfway, and matches the
  one of timeline transitions.
- Sound that starts later than the picture stays in sync in `render_composite`,
  `build_timeline` (trimmed clips), `wipe_video`, `overlay_video`,
  `compose_media`, `set_speed`, `reverse_video`, and `combine_effects`. New
  tests: `tests/test_late_sound.py`.
- `add_captions` and the labels of `annotate_video` no longer show a small empty
  box at line breaks with FFmpeg 8.0, the version of Ubuntu 26.04. New tests:
  `tests/test_line_breaks.py`.
- Short colour codes such as `#FA0` work in `add_captions`, where they made the
  render fail, and in `annotate_video`, which refused them. Codes with a wrong
  number of digits are reported clearly.
- Files whose sound starts later than the picture: `analyze_audio`,
  `find_cut_points`, and `music.duck_db` were early by that delay.

- Renders that never finished on FFmpeg 9.1 (the version CI installs on
  Windows). The shared audio settings now select the `twoloop` AAC coder,
  because the new default can loop forever when sound follows silence, and
  `wipe_video` pads its audio to a fixed length instead of endlessly.
- `render_composite` trims a video file on an audio track at the file's own
  frame rate. It used the project's rate, so when the two differed the wrong
  part of the sound was used, or none.
- The symlink escape test runs on Linux and Windows; it was always skipped
  in CI.
- `add_captions` finds fonts by name on Linux (with fontconfig), so captions
  no longer need a font file path there. Common Windows names such as Arial
  use the closest installed font. `arial black`, and `verdana bold` in
  `annotate_video`, now point to the right Windows files.
- `add_captions` no longer shows an extra blank line at each line break on
  Windows, or anywhere when the caption text contains Windows line endings.
- Timeline placement, overlap checks, and v1 migration used source frame
  counts as project frames, which misplaced clips whose fps differs from the
  project's. Placements already stored in v2 projects are not changed.
- `source_in_frame` at or past the source end is now rejected by add, update,
  validation, and build instead of producing an empty clip. Zero, negative,
  or non-finite rates and durations are reported instead of ignored.
- Trim times passed to FFmpeg keep microsecond precision; they were cut to six
  significant digits, which selected wrong frames in long sources.
- Two M5.4 tests in `tests/test_timeline.py` never requested the fixtures they
  used, so they and four dependent tests failed.

### Verified

- **M0 — MCP server runnability:** minimal `MCPServer` (mcp SDK 2.3.0, v2
  API) completed a full protocol cycle — `initialize`, `tools/list`,
  `tools/call` — against an SDK client over streamable-HTTP transport on
  `127.0.0.1:8765/mcp`. Temporary probe files removed afterwards.
- Environment: Python 3.14.3 venv; mcp 2.3.0; FFmpeg/ffprobe
  `2024-10-17-git-e1d1ba4cbc-full_build-www.gyan.dev` (gyan.dev full build)
  on PATH.
- **M2 — MCP server verified (2026-12-18):** path-containment suite 10/10
  (junction-escape check skipped — sandbox denies `mklink /J`); FFmpeg
  discovery/wrapper suite 6/6 against the real toolchain; HTTP smoke test
  spawned the real server and completed `initialize` + `tools/list`
  (`video-editor v0.1.0`, empty tool list as expected for M2).
- Sandbox behavior (corrected): confined shell can write/list/execute within
  the workspace **and** capture subprocess piped stdio — the earlier
  named-pipes denial claim was retracted after direct probing. Agent-side
  testing still uses the HTTP transport (D-007) to exercise the real server
  stack end-to-end.
- **M3 — inspection tools verified (2026-12-18):** in-process suite 10/10
  (lavfi fixture generation; listing all/category/bad-category; probe of a
  2 s 320×240 clip — h264, aac, 25 fps, 2.0 s duration; traversal /
  outside-input / missing-file error paths; status payload). Full suite
  re-run green (path safety 10/10, FFmpeg/config 6/6); HTTP smoke test
  extended and passing — `tools/list` returns exactly the three M3 tools,
  live calls succeed, and the traversal-path call returns `is_error=True`.
- **Output management verified (2026-12-19):** in-process suite 10/10 —
  rename happy path (payload + file move), missing source, existing target,
  same-name rename, traversal/nested target names, delete happy path
  (payload + file gone), missing file, traversal names. Fresh
  `create_server()` lists all 15 tools.
- **Crop and preview verified (2026-12-20):** in-process suite 16/16 —
  crop happy path (default name, 2 s output, box validated against the
  probed frame), crop + rescale (odd width forced even), out-of-bounds box,
  negative offset, fractional dimension ("must be a whole number"), missing
  input, overwrite refusal; preview single frame, multi-frame grid, default
  columns, timestamp clamping to the last frame, empty/negative timestamps,
   invalid column count, missing input. Full suite re-run green: all 9 suites,
   171 tests. Fresh `create_server()` lists all 21 tools.
- **Audio analysis verified (2026-12-20):** in-process suite 19/19 — DSP
  checks on synthetic PCM (square/sine envelopes, onset-gap merging, onset
  cap, 100 BPM click-track tempo, silent / DC / empty buffers); end-to-end
  `analyze_audio` on lavfi fixtures (8 s beat track: 60.00 BPM estimate,
  15 onsets, 17 loudness bins; 3 s tone: flat envelope, onsets detected);
  error paths (no audio stream, traversal path, missing file, empty path);
  PCM scratch cleanup verified. Full suite re-run green: 10 suites, 190
  tests; HTTP smoke passing with all 22 tools registered.
- **Asset registry verified (2026-12-21):** in-process suite 22/22 —
  registration + version bumps on re-register, self-source and
  duplicate-source rejection, kind/status filters (bad filter → actionable
  `is_error`), live `missing` status after external deletion, transitive
  lineage with unregistered-source stubs, cycle safety, and corrupt-registry
  tolerance.
- **Timeline tools verified (2026-12-21):** in-process suite 24/24 —
  project create + duplicate refusal, clip add (footage and previous-render
  references, multi-video-stream rejection), build with copy and reencode
  join methods, empty/unknown clip_ids errors, changed/missing clip re-probe
  failures, output non-overwrite, project listing with corrupt-document
  tolerance, delete keeps renders. Full suite re-run green: 12 suites, 236
  tests; HTTP smoke passing with all 32 tools registered.

### Known issues

- Junction-escape unit check skips itself under the DSH sandbox (`mklink /J`
  → "Access is denied"); core containment is covered by the traversal and
  absolute-path checks. Leave this alone
- M5.4 timeline limits (documented, not bugs): `build_timeline` renders the
  single video track sequentially — audio-track clips are stored but can't be
  built (a video-track clip must contain exactly one video stream); per-clip
  `volume` is stored but never applied by the join; no cross-track /
  picture-in-picture compositing (deferred to the M6 multi-track compositor);
  the re-encode normalize path targets AAC 44.1 kHz by design (the
  stream-copy path preserves source sample rates).
