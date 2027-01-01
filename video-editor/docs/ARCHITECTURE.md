# Architecture

## Purpose

A Model Context Protocol server that exposes video-editing operations as MCP
tools so AI agents can inspect footage, edit it, and produce finished videos.
FFmpeg is the engine; the server is a safety layer around it.

## Component overview

```
┌────────────┐  stdio (JSON-RPC 2.0)   ┌──────────────────────────────────┐
│  MCP host  │◄───────────────────────►│  video-editor server (Python)    │
│ (agent/DSH)│   streamable-HTTP       │  MCPServer (mcp SDK v2)          │
└────────────┘   (testing only)        │                                  │
                                       │  tools/  inspection · editing ·  │
                                       │          effects · outputs       │
                                       │          captions · compose      │
                                        │          analysis · registry ·   │
                                        │          timeline               │
                                       │  project.py  path containment    │
                                       │  config.py   ffmpeg discovery    │
                                       │  media/    ffmpeg · probe ·      │
                                       │          audio_analysis          │
                                       └───────┬──────────────┬───────────┘
                                               │ argv, shell=False
                                     ┌─────────▼──────┐ ┌─────▼─────────┐
                                     │ ffmpeg.exe     │ │ ffprobe.exe   │
                                     │ (reads input/, │ │ (inspection)  │
                                     │  writes output/)│ └───────────────┘
                                     └────────────────┘
```

Data flow: the host calls a tool → the tool resolves/validates its paths via
`project.py` → inspection calls `ffprobe`, editing calls `ffmpeg` (argv list,
`shell=False`, timeout, stderr tail captured for error messages) → results
land only in `output/` (timeline plans in `projects/`, registry state in
`.registry/`) → tool returns structured data or an MCP tool error.

## Module plan (`src/video_editor/`)

```
src/video_editor/
├── __init__.py
├── server.py          # MCPServer app, tool registration, stdio entrypoint
├── cli.py             # the `syntframe` command of the installed package
├── project.py         # project root, path resolution + containment rules
├── asset_registry.py  # persistent provenance registry (.registry/assets.json):
│                      # atomic writes, lock, lineage, live status (D-018)
├── timeline.py        # timeline project documents under projects/: tracks,
│                      # placed clips, builds, probe snapshots (D-020..D-022)
├── timing.py          # exact source/timeline frame arithmetic and source trim
│                      # validation, shared by add/update/validate/build (D-027)
├── layout.py          # where a timeline clip goes in the frame
├── titles.py          # settings and styles of timeline titles
├── transitions.py     # transition names shared by wipe_video and timelines
├── config.py          # ffmpeg/ffprobe discovery (env → PATH → own install)
├── ffmpeg_install.py  # --install-ffmpeg: download a fixed build (D-030)
├── media/
│   ├── __init__.py
│   ├── ffmpeg.py      # argv wrapper: run_ffmpeg / run_ffprobe, timeout,
│   │                  # error extraction (stderr tail)
│   ├── probe.py       # ffprobe JSON → typed media summary (D-012), shared
│   │                  # by the inspection and output tools
│   └── audio_analysis.py  # in-process tempo / onset / loudness analysis
└── tools/
    ├── __init__.py
    ├── common.py      # shared helpers: path/output resolution, output
    │                  # inventory, render result, EDIT_TIMEOUT (D-003, D-017)
    ├── inspection.py  # list_input_files, get_media_info, get_project_status
    ├── editing.py     # trim_video, concatenate_videos (M4)
    ├── effects.py     # extract_thumbnail, preview_frames, apply_color,
    │                  # set_volume, fade, scale_video, crop_video,
    │                  # apply_blur, apply_sharpen, set_speed, rotate_video,
    │                  # flip_video, letterbox_video, apply_vignette,
    │                  # apply_color_temperature, normalize_loudness,
    │                  # add_echo, apply_film_grain, apply_tint, apply_gamma,
    │                  # apply_pixelate, reverse_video, combine_effects
    ├── green_screen.py # replace_background (green or blue screen)
    ├── lut.py         # apply_lut (.cube colour looks)
    │                  # (D-025, D-026)
    ├── outputs.py     # list_output_files, get_output_info, delete_output,
    │                  # rename_output (M4)
    ├── captions.py    # add_captions (drawtext burn-in)
    ├── speech.py      # create_subtitles (speech to .srt)
    ├── speech_worker.py # runs the speech recognition in its own process
    ├── drawn_text.py  # measures text; draws lines apart for FFmpeg 8.0
    ├── subtitles.py   # .srt files for add_captions
    ├── compose_media.py # compose_media (music / SFX / image overlays)
    ├── ducking.py     # music ducking for compose_media
    ├── overlay_video.py # overlay_video (video-on-video PiP, D-024)
    ├── wipe_video.py  # wipe_video (before/after wipe transition, xfade)
    ├── spotlight_video.py # spotlight_video (freeze, dim, zoom, resume, D-028)
    ├── annotate_video.py # annotate_video (freeze, circle/arrow, label, resume)
    ├── freeze.py      # shared freeze timing, audio gap and render
    ├── analysis.py    # analyze_audio
    ├── cut_points.py  # find_cut_points (shot changes and pauses)
    ├── montage.py     # create_montage (cuts on the beat; see media/beats.py)
    ├── pauses.py      # remove_pauses (cuts pauses out of speech)
    ├── noise.py       # reduce_noise (hiss, hum)
    ├── reframe.py     # reframe_video (vertical and other shapes)
    ├── stabilize.py   # stabilize_video (camera shake)
    ├── registry.py    # register_asset, list_assets, get_asset_info,
    │                  # get_asset_history (D-018)
    ├── title_graph.py # draws timeline titles for render_composite
    └── timeline.py    # create/add/update/remove/layout/title/transition/add_track/build/list/get/
                       # delete timeline projects (M5.1..M5.2, D-020..D-022)
```

Deviation from the original plan (recorded in DECISIONS.md D-010/D-012):
ffprobe JSON probing is a thin layer on `media/ffmpeg.py` (`run_ffprobe`)
with the typed summary built in `media/probe.py`, shared by the inspection
and output tools so both report the same structure. `state.py` was dropped:
`get_project_status` derives everything live from the filesystem and
toolchain; the server never parses the markdown progress files.

Entry point: `video-editor/run_server.py` at the project root inserts `src/`
into `sys.path` and calls `video_editor.server.main()`. No packaging step is
required (D-009); the MCP host config points `command` at the venv Python and
`args` at `run_server.py`. The installed package has the command `syntframe`
(`cli.py`) instead (D-029).

## Path safety (D-005)

`project.py` is the single owner of file resolution:

1. Relative arguments resolve against the project root: `video-editor/` in a
   checkout, `~/SyntFrame` for the installed package, or `VIDEO_EDITOR_PROJECT`.
2. Inputs resolve inside `input/footage/` or `input/resources/<cat>/`;
   media tools additionally accept previous renders under `output/` as
   chain inputs (D-020, via `resolve_chain_input`). The resolved real path
   must stay under the project root
   (`Path.resolve()` + `is_relative_to` check — catches `..` and symlink
   escapes).
3. Absolute paths outside the root are rejected; absolute paths inside the
   root are accepted only if they pass the same containment check.
4. `output_name` must be a bare filename (no separators, no traversal);
   renders go to `output/`; an existing output file is **not** overwritten —
   the tool errors instead (D-003).
5. Input files are opened by FFmpeg read-only; the server never writes,
   moves, or deletes anything under `input/`.

## FFmpeg invocation (D-001, D-004)

- Always argv lists, `shell=False`; no string interpolation into commands.
- Timeouts on every subprocess call; on timeout the process is killed and
  the tool returns an error.
- Exit code checked; on failure, a trimmed stderr tail (last ~2 KB) is
  included in the MCP error message — actionable, but not a raw dump.
- On Windows, spawned without a console window (`CREATE_NO_WINDOW`) so headless
  hosts stay clean.
- Trim defaults to re-encode (`libx264`/`aac`) for frame accuracy; concat
  probes all inputs first and re-encodes when streams are incompatible.

## Transports (D-007)

- **Production:** `server.run(transport="stdio")` — the MCP host spawns the
  process; JSON-RPC flows over stdin/stdout.
- **Agent-side testing:** `server.run(transport="streamable-http",
  host="127.0.0.1", port=<test port>, streamable_http_path="/mcp")` —
  required because the DSH confinement blocks named pipes, so an agent shell
  cannot capture a stdio subprocess's output. This is a testing constraint,
  not a product constraint; the host spawns real servers outside confinement.
- The server code is transport-agnostic: both modes are `MCPServer.run(...)`
  arguments.

## State and progress files (D-006)

`CHANGELOG.md` and `DECISIONS.md` are the source of truth, updated after every
significant task (`PROJECT_STATUS.md` and `TODO.md` are local notes, not in the
repository). `get_project_status` does
**not** read them: it reports live state derived from the filesystem and
FFmpeg toolchain (D-012), so agents see authoritative project state through
MCP. A future render log under `output/` may be added in the backlog.

## Testing strategy

- Unit-ish checks for path containment and config discovery run with plain
  `venv\Scripts\python.exe` (no pytest dependency required; tests use
  `assert` + a tiny runner, or pytest if later added).
- Integration tests (M5) start the server over streamable-HTTP on a loopback
  test port, connect with an SDK `ClientSession`, generate fixture clips with
  `ffmpeg -f lavfi -i testsrc2 ...`, and drive the full tool chain.
- FFmpeg behavior itself is verified out-of-band (`ffprobe` on outputs) so
  test assertions check real media facts, not just exit codes.
