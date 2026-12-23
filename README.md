# Video Editor MCP

An MCP (Model Context Protocol) server that lets AI agents inspect footage,
perform edits, and produce finished videos. FFmpeg is the editing engine;
the server exposes **meaningful editing operations** as MCP tools — never raw
shell commands.

## Principles

- **Non-destructive** — input files are never modified or moved; every render
  is written to `output/`.
- **Fixed tool surface** — no unrestricted shell execution over MCP. The
  server runs a known set of operations, nothing else.
- **Path safety** — every file argument is resolved and confined to the
  project root; traversal (`..`), absolute escapes, and symlink escapes are
  rejected. Writes happen only under `output/`.
- **Minimal dependencies** — one pip package (`mcp`); FFmpeg/ffprobe are
  external binaries.
- **Traceable state** — the markdown progress files in this directory
  (`PROJECT_STATUS.md`, `CHANGELOG.md`, `DECISIONS.md`, `TODO.md`) are the
  source of truth and are updated after every significant task.

## Layout

```
video-editor/
├── input/
│   ├── footage/            # source video files (read-only for the server)
│   └── resources/
│       ├── images/         # stills / overlays
│       ├── audio/          # music, narration
│       │   ├── music/          # library music for compose_media
│       │   └── sound_effects/  # library SFX for compose_media
│       ├── fonts/          # title fonts
│       └── other/          # anything else
├── output/                 # all rendered results land here
├── projects/               # timeline project plans (JSON documents)
├── .registry/              # asset provenance registry (created at runtime)
├── src/                    # server + tool implementation (Python package)
├── tests/                  # integration tests
├── docs/
│   ├── ARCHITECTURE.md     # design, module plan, safety model
│   ├── MCP_TOOLS.md        # tool reference (parameters, returns, errors)
│   └── USAGE.md            # install, register with an MCP host, workflows
├── PROJECT_STATUS.md       # current milestone + verified environment
├── CHANGELOG.md            # notable changes
├── DECISIONS.md            # accepted design decisions
├── TODO.md                 # milestone checklist
└── requirements.txt        # pip dependency: mcp
```

## Setup

1. Python 3.10+ (a venv lives at the workspace root: `venv/`).
2. `venv\Scripts\pip install -r requirements.txt`
3. Make sure `ffmpeg` and `ffprobe` are on PATH, or set
   `VIDEO_EDITOR_FFMPEG` / `VIDEO_EDITOR_FFPROBE` to their full paths.
4. Drop footage into `input/footage/` and supporting assets into
   `input/resources/<category>/`.

## Running

- **Production (stdio)** — the MCP host spawns the server; see
  `docs/USAGE.md` for the host configuration snippet.
- **Local testing (streamable HTTP)** — for environments where spawning a
  stdio subprocess from an agent shell is restricted; see
  `docs/ARCHITECTURE.md` § Transports.
- **Stop a local server** — `python run_server.py --stop` (D-023) force-kills
  the `--http` server and any FFmpeg children by its recorded PID.

## Tools

**36 tools** are implemented (full specs in `docs/MCP_TOOLS.md`), registered
in module order: inspection → editing → effects → outputs → captions →
compose → analysis → registry → timeline.

| Tool | Purpose |
| --- | --- |
| `list_input_files` | Inventory footage/resources under `input/` |
| `get_media_info` | ffprobe summary of any input file |
| `get_project_status` | Server identity, toolchain, input counts, output inventory |
| `trim_video` | Cut a segment out of an input clip |
| `concatenate_videos` | Join clips in order into one video |
| `extract_thumbnail` | Grab a single frame as a PNG (no re-encode) |
| `preview_frames` | Contact-sheet PNG of frames at given timestamps |
| `apply_color` | Adjust brightness/contrast/saturation (`eq`) |
| `set_volume` | Change audio volume (video stream copied) |
| `fade` | Fade video and audio in/out |
| `scale_video` | Resize with aspect-ratio preservation |
| `crop_video` | Crop to a box, with optional rescale |
| `apply_blur` | Gaussian blur (`gblur`) |
| `apply_sharpen` | Unsharp mask (`unsharp`, luma only) |
| `combine_effects` | Chain several effects in a single render |
| `list_output_files` | Inventory rendered results |
| `get_output_info` | ffprobe summary of a rendered file |
| `delete_output` | Permanently delete one output file |
| `rename_output` | Rename one output file |
| `add_captions` | Burn styled subtitles into a video |
| `compose_media` | Compose footage with images, music, and sound effects |
| `overlay_video` | Picture-in-picture: overlay one video on another (position, size, timing, audio mode) |
| `analyze_audio` | Analyze an audio track |
| `register_asset` | Record a file (with lineage sources) in the asset registry |
| `list_assets` | List registry entries, optionally filtered by kind/status |
| `get_asset_info` | Registry entry for one asset, with live status |
| `get_asset_history` | Walk an asset's lineage chain transitively |
| `create_timeline_project` | Start a timeline project under `projects/` (video + audio tracks) |
| `add_timeline_clip` | Place a clip (footage, resource, or render) on a track at a frame range |
| `update_timeline_clip` | Edit a clip's placement; validated before anything is written |
| `remove_timeline_clip` | Remove a clip; its id is retired, never reused |
| `add_timeline_track` | Add another video or audio track |
| `build_timeline` | Validate the project, then render selected clips into `output/` |
| `list_timeline_projects` | List timeline projects with clip/build counts |
| `get_timeline_project` | Full timeline project document (tracks, clips, builds) |
| `delete_timeline_project` | Delete a project plan; its renders are kept |

## Status

See `PROJECT_STATUS.md` for the live milestone state and verified environment.
