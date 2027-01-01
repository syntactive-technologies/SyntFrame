# Video Editor MCP

Website: https://syntactive.io/syntframe/

An MCP (Model Context Protocol) server that lets AI agents inspect footage,
perform edits, and produce finished videos. FFmpeg is the editing engine; the
server exposes **meaningful editing operations** as MCP tools, never raw
shell commands.

## Feature highlights

- **70 tools across 9 groups**: inspection, editing, effects, outputs,
  captions, composition, audio analysis, asset provenance, and timeline
  projects.
- **Non-destructive by design**: input files are never modified or moved,
  every render lands in `output/`, and existing outputs are never
  overwritten.
- **Safe by construction**: no unrestricted shell execution, and every file
  argument is resolved and confined to the project.
- **Lightweight**: one direct pip dependency (`mcp`); FFmpeg and ffprobe are
  external binaries.
- **Timeline projects**: place clips on video and audio tracks, validate the
  plan, then render the sequence in one build.
- **Provenance tracking**: an asset registry records every derived file and
  its lineage chain.
- **Beat-aware planning**: audio analysis (tempo, onsets, loudness) helps
  place cuts and effects on the beat.

## Contents

- [Feature highlights](#feature-highlights)
- [Demo](#demo)
- [Setup](#setup)
- [Project layout](#project-layout)
- [Running](#running)
- [Tools](#tools)
- [Documentation](#documentation)
- [Principles](#principles)
- [Status](#status)
- [License](#license)

## Demo

Simple fade-in, music overlay and fade-out. The most basic form of video editing with raw footage and music provided:

[![Watch the SyntFrame demo](https://syntactive.io/static/syntframe/images/showcase-poster.png)](https://syntactive.io/static/syntframe/videos/City%20Life%20Showcase.mp4)

<!--
**Trim**

 TODO: GIF (trim): show trim_video cutting a segment, then
     concatenate_videos joining the pieces back together.
     Suggested asset: assets/demo/trim.gif

**Effects**

<!-- TODO: GIF (effects): a before/after sweep of apply_color, apply_blur,
     apply_sharpen, fade, and set_speed on one clip.
     Suggested asset: assets/demo/effects.gif

**Captions**

<!-- TODO: GIF (captions): add_captions burning styled subtitles (font, size,
     outline, alignment) into a clip.
     Suggested asset: assets/demo/captions.gif

**Compose**

<!-- TODO: GIF (compose): compose_media layering background music and an image
     overlay, plus overlay_video picture-in-picture on the same footage.
     Suggested asset: assets/demo/compose.gif

**Timeline**

<!-- TODO: GIF (timeline): create_timeline_project, add_timeline_clip on
     multiple tracks, then build_timeline rendering the sequence.
     Suggested asset: assets/demo/timeline.gif -->

## Setup

### With one command

You need [uv](https://docs.astral.sh/uv/getting-started/installation/), Git, and
FFmpeg. SyntFrame does not include FFmpeg; install it with:

| System | Command |
|---|---|
| Windows | `winget install Gyan.FFmpeg` |
| Debian, Ubuntu | `sudo apt install ffmpeg fontconfig` |
| macOS (not tested) | `brew install ffmpeg-full && brew link --force ffmpeg-full` |

In a new terminal, `ffmpeg -version` and `ffprobe -version` should now both
work. On Windows and Linux, SyntFrame can also download FFmpeg itself (206 MB on
Windows, 65 MB on Linux), for its own use only:

```
uvx --from git+https://github.com/syntactive-technologies/SyntFrame syntframe --install-ffmpeg
```

This command downloads SyntFrame and shows its version:

```
uvx --from git+https://github.com/syntactive-technologies/SyntFrame syntframe --version
```

Then tell your MCP host to start it, for example in the common `mcpServers`
format:

```json
{
  "mcpServers": {
    "syntframe": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/syntactive-technologies/SyntFrame", "syntframe"]
    }
  }
}
```

Or in Claude Code:

```
claude mcp add syntframe -- uvx --from git+https://github.com/syntactive-technologies/SyntFrame syntframe
```

The first start makes the folder `SyntFrame` in your home folder. Put your
videos in `SyntFrame/input/footage/`; finished videos appear in
`SyntFrame/output/`. For another folder, add `"--project", "/path/to/folder"`
to the end of `args`, or set `VIDEO_EDITOR_PROJECT`.

### From a checkout

For development, or to keep everything in one folder:

1. Python 3.13 or newer (CI tests 3.13, 3.14, and 3.15).
2. Create a virtual environment and install dependencies:

   ```powershell
   py -3.14 -m venv venv
   .\venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```

   The only direct dependency is the official `mcp` SDK; the rest are
   transitive requirements pinned for a reproducible install.

   Optional: `pip install -r requirements-speech.txt` adds speech recognition
   for `create_subtitles` (not yet possible on Python 3.15).
3. Make sure `ffmpeg` and `ffprobe` are on PATH, or point the server at them
   with `VIDEO_EDITOR_FFMPEG` and `VIDEO_EDITOR_FFPROBE` environment
   variables. The exact build we develop and test against (download URL +
   SHA256) is pinned in [ffmpeg.pin](ffmpeg.pin).
4. Drop source clips into `video-editor/input/footage/` and supporting assets
   (images, music, sound effects, fonts) into
   `video-editor/input/resources/<category>/`.

## Project layout

```
.
├── run_server.py               # entrypoint: stdio (default), --http, --stop, --install-ffmpeg
├── pyproject.toml              # the installable package, command `syntframe`
├── requirements.txt            # pip dependencies (direct: mcp)
├── requirements-speech.txt     # optional: speech recognition
├── ffmpeg.pin                  # pinned FFmpeg build (URL + SHA256)
├── README.md
├── LICENSE                     # Apache 2.0
├── CHANGELOG.md                # notable changes
├── DECISIONS.md                # accepted design decisions (D-001 and on)
└── video-editor/               # the server project
    ├── src/video_editor/       # Python package: server, tools, media helpers
    ├── tests/                  # test suite (run with pytest)
    ├── docs/
    │   ├── ARCHITECTURE.md     # design, module plan, safety model
    │   ├── MCP_TOOLS.md        # tool reference (parameters, returns, errors)
    │   └── USAGE.md            # install, MCP host registration, workflows
    ├── input/
    │   ├── footage/            # source clips (read-only for the server)
    │   └── resources/
    │       ├── images/         # stills and overlays
    │       ├── audio/
    │       │   ├── music/      # background music for compose_media
    │       │   └── sound_effects/  # SFX for compose_media
    │       ├── fonts/          # caption/title fonts
    │       └── other/          # anything else
    ├── output/                 # all rendered results land here
    ├── projects/               # timeline project plans (JSON documents)
    └── .registry/              # asset provenance registry (created at runtime)
```

## Running

These are the ways to run a checkout; see [Setup](#setup) for the installed
command.

**Production (stdio).** The MCP host spawns the server; stdout carries
JSON-RPC only. Configure your host to launch the venv Python with the
repo-root `run_server.py` as the argument. Example using the common
`mcpServers` format (Windows paths shown):

```json
{
  "mcpServers": {
    "video-editor": {
      "command": "C:\\path\\to\\SyntFrame\\venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\SyntFrame\\run_server.py"]
    }
  }
}
```

On Linux or macOS, use `venv/bin/python` with the absolute path to
`run_server.py` instead.

**Local testing (streamable HTTP, loopback only).** For environments where
spawning a stdio subprocess from an agent shell is restricted:

```
python run_server.py --http 8765
```

The endpoint is `http://127.0.0.1:8765/mcp`; `GET /health` returns a liveness
report (status, version, uptime, selfcheck). Stop the server with `Ctrl+C`,
or from another shell with `python run_server.py --stop`, which force-kills
the recorded process tree, including any FFmpeg children (D-023).

## Tools

**70 tools** are implemented. Full specifications (parameters, returns,
  errors) are in [video-editor/docs/MCP_TOOLS.md](video-editor/docs/MCP_TOOLS.md).
Groups, in registration order:

**Inspection**

| Tool | Purpose |
| --- | --- |
| `list_input_files` | Inventory footage and resources under `input/` |
| `get_media_info` | ffprobe summary of any input file (format, streams, fps, audio) |
| `get_project_status` | Server identity, toolchain versions, input counts, output inventory |

**Editing**

| Tool | Purpose |
| --- | --- |
| `trim_video` | Cut a `[start, end)` segment out of an input clip |
| `concatenate_videos` | Join two or more clips, in order, into one video |
| `extract_audio` | Save the audio track as an audio file |

**Effects**

| Tool | Purpose |
| --- | --- |
| `extract_thumbnail` | Grab a single frame as a PNG (no re-encode) |
| `preview_frames` | Contact-sheet PNG of frames at given timestamps |
| `apply_color` | Adjust brightness, contrast, and saturation (`eq`) |
| `set_volume` | Scale audio volume; the video stream is copied through |
| `fade` | Fade video and audio in and/or out |
| `scale_video` | Resize with aspect-ratio preservation; optional `fps` sets the output frame rate |
| `crop_video` | Crop a rectangular box, with optional rescale |
| `apply_blur` | Gaussian blur (`gblur`) |
| `apply_sharpen` | Unsharp mask (`unsharp`, luma only) |
| `set_speed` | Change playback speed (0.1x to 10x), audio retimed |
| `rotate_video` | Rotate by 90, 180, or 270 degrees |
| `flip_video` | Mirror horizontally and/or vertically |
| `reframe_video` | Make a vertical, square or other version: follow the subject with a crop, or use a blurred background |
| `letterbox_video` | Add black bars around the frame |
| `apply_vignette` | Darken the frame corners |
| `apply_color_temperature` | Shift color temperature in kelvin |
| `normalize_loudness` | Loudness-normalize the audio track (`loudnorm`) |
| `add_echo` | Add an echo to the audio track (`aecho`) |
| `apply_film_grain` | Add film grain (animated or static, `noise`) |
| `apply_tint` | Tint the whole image (hue/saturation/lightness, `colorize`) |
| `apply_gamma` | Adjust gamma globally or per RGB channel (`lutyuv` lookups) |
| `apply_pixelate` | Pixelated look (two-stage `scale` with `neighbor`) |
| `blur_region` | Blur or pixelate a fixed rectangle of the frame |
| `apply_hue` | Shift hue, saturation, and brightness |
| `deinterlace` | Turn interlaced footage into progressive |
| `reverse_video` | Play the clip in reverse (`reverse`; audio reversed too) |
| `combine_effects` | Chain several of the above in a single render (19 effect types) |
| `apply_lut` | Apply the colour look of a `.cube` file, with adjustable strength |

**Outputs**

| Tool | Purpose |
| --- | --- |
| `list_output_files` | Inventory rendered results in `output/` |
| `get_output_info` | ffprobe summary of a rendered file |
| `delete_output` | Permanently delete one output file |
| `rename_output` | Rename one output file (outputs are never overwritten) |

**Captions**

| Tool | Purpose |
| --- | --- |
| `add_captions` | Burn styled subtitles, written out or from an `.srt` file (per-caption font, size, color, outline, box, alignment), if wanted with the word being said in another color |

**Composition**

| Tool | Purpose |
| --- | --- |
| `compose_media` | Layer background music (with optional ducking under speech), sound effects, and image overlays in one render |
| `overlay_video` | Picture-in-picture: one video on another (position, size, timing, audio mode) |
| `wipe_video` | Join two clips with a transition (wipe, slide, fade, dissolve) |
| `spotlight_video` | Freeze a frame, dim all but one detail, zoom to it and back, resume playback |
| `annotate_video` | Freeze a frame, mute its colours, draw a circle or arrow with a label, resume playback |
| `replace_background` | Replace a green or blue screen with a picture or video |

**Analysis and repair**

| Tool | Purpose |
| --- | --- |
| `analyze_audio` | Duration, estimated tempo/BPM, onsets, and loudness profile of any audio track |
| `create_subtitles` | Recognise speech and write it as an `.srt` file (optional install) |
| `remove_pauses` | Cut the pauses out of speech in one call |
| `create_montage` | Cut clips to the beat of a song in one call |
| `find_cut_points` | Shot changes and pauses, as times to cut at |
| `reduce_noise` | Remove steady noise such as hiss and hum; learns the noise from a pause |
| `stabilize_video` | Smooth out camera shake, and report how much is left |

**Asset registry**

| Tool | Purpose |
| --- | --- |
| `register_asset` | Record a file, with optional lineage sources, in the registry |
| `list_assets` | List registry entries, optionally filtered by kind or status |
| `get_asset_info` | Registry entry for one asset, with live status |
| `get_asset_history` | Walk an asset's lineage chain transitively |

**Timeline**

| Tool | Purpose |
| --- | --- |
| `create_timeline_project` | Create an empty project under `projects/` (video + audio tracks) |
| `add_timeline_clip` | Place a clip (footage, resource, or render) on a track at a frame range |
| `add_timeline_track` | Add another video or audio track |
| `update_timeline_clip` | Edit a clip's placement; validated before anything is written |
| `set_timeline_clip_layout` | Place a clip or logo in part of the frame: picture-in-picture, split screen, opacity |
| `set_timeline_title` | Add or change a title on top of the clips: title cards, name labels, credits |
| `remove_timeline_title` | Remove a title |
| `set_timeline_transition` | Blend a clip into the next one: fade, wipe, slide, and more, with a sound crossfade |
| `remove_timeline_clip` | Remove a clip; its id is retired and never reused |
| `build_timeline` | Validate the project, then join the selected clips into one video |
| `render_composite` | Render the project as layers: overlapping video tracks, gaps, and mixed audio; with a fast preview |
| `list_timeline_projects` | List timeline projects with clip and build counts |
| `get_timeline_project` | Full project document (tracks, clips, build history) |
| `delete_timeline_project` | Delete a project plan; its renders are kept |

## Documentation

- [video-editor/docs/USAGE.md](video-editor/docs/USAGE.md): installation,
  MCP host registration, example workflows, and troubleshooting.
- [video-editor/docs/MCP_TOOLS.md](video-editor/docs/MCP_TOOLS.md): the full
  tool reference with parameters, return shapes, and error behavior.
- [video-editor/docs/ARCHITECTURE.md](video-editor/docs/ARCHITECTURE.md):
  component design, module plan, transports, and the safety model.
- Change and decision records at the repo root: [CHANGELOG.md](CHANGELOG.md)
  and [DECISIONS.md](DECISIONS.md).

## Principles

- **Non-destructive**: input files are never modified or moved; every render
  is written to `output/`, and existing outputs are never overwritten (D-003).
- **Fixed tool surface**: no unrestricted shell execution over MCP. The
  server runs a known set of operations, nothing else.
- **Path safety**: every file argument is resolved and confined to the
  project; traversal (`..`), absolute escapes, and symlink escapes are
  rejected (D-005). Writes happen only under `output/`.
- **Minimal dependencies**: one direct pip package (`mcp`); FFmpeg/ffprobe
  are external binaries, launched as argv lists with `shell=False`.
- **Structured errors**: tool failures surface as MCP tool errors with an
  `is_error` flag and actionable detail (stderr tail, validation list),
  never silent success (D-011).
- **Traceable state**: `CHANGELOG.md` and `DECISIONS.md` at the repo root
  record what changed and why.

## Status

- **70 tools** registered across 9 groups.
- GitHub Actions runs the test suite on Windows and Linux with Python 3.13,
  3.14, and 3.15.

## License

Apache 2.0. See [LICENSE](LICENSE) for the full text.
