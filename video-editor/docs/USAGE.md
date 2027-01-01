# Usage

## Install with one command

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

- **Speech recognition** (`create_subtitles`): use
  `syntframe[speech] @ git+https://github.com/syntactive-technologies/SyntFrame` after `--from`. Not yet possible on Python 3.15;
  if uv picks that, add `"--python", "3.14"` before `"--from"`.
- **Update:** run `uvx --refresh --from git+https://github.com/syntactive-technologies/SyntFrame syntframe --version`, then restart
  the host.
- **FFmpeg from `--install-ffmpeg`:** a fixed [BtbN](https://github.com/BtbN/FFmpeg-Builds)
  build (GPL), checked against its checksum. It is kept in
  `%LOCALAPPDATA%\SyntFrame\ffmpeg` or `~/.local/share/SyntFrame/ffmpeg`, and
  used only when there is no FFmpeg on PATH. Delete that folder to remove it.
- **Testing over HTTP:** add `--http 8765` and stop it with `Ctrl+C`.
- **`uvx` or FFmpeg not found:** desktop apps do not always see the same PATH
  as a terminal. Give the full path of `uvx` as `command`, and set
  `VIDEO_EDITOR_FFMPEG` and `VIDEO_EDITOR_FFPROBE` in the host's `env`.

The next sections are for a checkout of the repository.

## Install from a checkout

### 1. Create a virtual environment

Install Python 3.13 or newer (the commands below use 3.14), then open a terminal in the project root (the directory containing `run_server.py` and `requirements.txt`).

**Windows — PowerShell**

```powershell
py -3.14 -m venv venv
.\venv\Scripts\Activate.ps1
```

**Linux — Bash**

```bash
python3.14 -m venv venv
source venv/bin/activate
```

If your Linux distribution does not provide the `venv` module, install the Python venv package matching your Python version. For example, on Debian or Ubuntu systems that provide Python 3.14:

```bash
sudo apt install python3.14-venv
```

To leave the virtual environment, run `deactivate`.

### 2. Install Python dependencies

With the virtual environment activated:

```bash
python -m pip install -r requirements.txt
```

The only direct pip dependency is `mcp` (>=2.3, <3).

Optional: speech recognition, for `create_subtitles`. It takes about 370 MB, and
the first use of a model downloads that too (480 MB for the default). It runs on
your computer; nothing is uploaded.

```bash
python -m pip install -r requirements-speech.txt
```

Python 3.15 cannot install it yet, because `onnxruntime` has no build for it.

### 3. Install FFmpeg

Both `ffmpeg` and `ffprobe` must be available on `PATH`. Verify the installation:

```bash
ffmpeg -version
ffprobe -version
```

On Debian or Ubuntu:

```bash
sudo apt install ffmpeg fontconfig
```

On Windows, run `winget install Gyan.FFmpeg`, or install another FFmpeg build
and add its `bin` directory to `PATH`.

On both, `python run_server.py --install-ffmpeg` downloads a build for SyntFrame
only, without changing `PATH`.

Alternatively, set the executable paths explicitly.

**Windows — PowerShell**

```powershell
$env:VIDEO_EDITOR_FFMPEG = "C:\path\to\ffmpeg.exe"
$env:VIDEO_EDITOR_FFPROBE = "C:\path\to\ffprobe.exe"
```

**Linux — Bash**

```bash
export VIDEO_EDITOR_FFMPEG="/path/to/ffmpeg"
export VIDEO_EDITOR_FFPROBE="/path/to/ffprobe"
```

These environment variables apply to the current shell session. If your MCP host launches the server independently, configure the variables in the host's environment instead.

Executable discovery checks the environment variables first, then `PATH`. See `DECISIONS.md` D-008.

### 4. Add input files

Place source footage in `input/footage/` and supporting assets in the appropriate directory:

```text
input/
├── footage/
└── resources/
    ├── images/
    ├── audio/
    ├── fonts/
    └── other/
```

Edited files are written to `output/`. The server does not modify source files.

## Register with an MCP host (stdio)

Configure your MCP host to launch the server using the virtual environment's Python executable and the absolute path to `run_server.py`.

The following examples use the common `mcpServers` configuration format. Replace the paths with your own.

**Windows**

```json
{
  "mcpServers": {
    "video-editor": {
      "command": "C:\\path\\to\\video-editor\\venv\\Scripts\\python.exe",
      "args": [
        "C:\\path\\to\\video-editor\\run_server.py"
      ]
    }
  }
}
```

**Linux**

```json
{
  "mcpServers": {
    "video-editor": {
      "command": "/path/to/video-editor/venv/bin/python",
      "args": [
        "/path/to/video-editor/run_server.py"
      ]
    }
  }
}
```

The host starts the server as a subprocess and communicates with it over stdin/stdout using MCP.

The server writes edited files to `output/` and does not modify `input/`.

Exact registration syntax varies by host. Consult your host's MCP documentation for its configuration location and supported options.

## Local testing without a host (Streamable HTTP)

For local testing, or when an MCP host cannot spawn the server over stdio, start the server on a loopback HTTP port.

From the project root, with the virtual environment activated:

```bash
python run_server.py --http 8765
```

Connect an MCP client using the endpoint:

```text
http://127.0.0.1:8765/mcp
```

The client can initialize the session, list available tools and invoke them as needed. Stop the server with `Ctrl+C`, or from another shell with `python run_server.py --stop` (D-023) — handy once the terminal that started it is gone.

Keep this endpoint on loopback for local testing. Do not expose it directly to the internet.

## Typical agent workflow

1. `list_input_files` — inspect available footage.
2. `get_media_info` — inspect durations, resolutions and codecs.
3. `trim_video` — create clips from the useful segments.
4. `concatenate_videos` — combine clips in story order.
5. `overlay_video` — overlay a second video (e.g. a facecam) in a corner, if needed.
   `wipe_video` — join two clips with a moving wipe boundary (before/after
   reveal), if needed.
   `spotlight_video` — freeze, highlight and zoom to a detail, if needed.
   `annotate_video` — freeze and draw a circle or arrow with a label, if needed.
6. `list_output_files` / `get_output_info` — verify the result.
7. `get_project_status` — check project state and FFmpeg availability.

See `MCP_TOOLS.md` for the full tool reference.

## Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| `ffmpeg was not found on PATH` | Install FFmpeg (see the top of this page) and restart the host. If it is installed, add it to `PATH` or set `VIDEO_EDITOR_FFMPEG` and `VIDEO_EDITOR_FFPROBE` in the server's environment. |
| `path escapes project root` | Use a path within the project root. For source media, use a relative path under `input/`. |
| `output exists` | The server refuses to overwrite existing files (D-003). Choose a new `output_name` or remove the old output yourself. |
| `font '...' not found` on Linux | Run `fc-list : family` for the installed names. Named fonts need the `fc-match` command (package `fontconfig`); a font file path always works. |
| `create_subtitles needs the optional package faster-whisper` | Install with `syntframe[speech]` (see the top of this page), or in a checkout run `python -m pip install -r requirements-speech.txt` in the server's environment, then restart the server. |
| Truncation or missing audio in concatenation | Inspect the input streams with `get_media_info` and check the server logs. |
| Server won't start under a host | Check the host logs, executable paths and environment. Run `python run_server.py` manually to inspect any startup traceback. |
