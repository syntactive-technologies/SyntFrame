"""Bootstrap script: make ``src/`` importable, then serve.

Usage:
    python run_server.py                # stdio (production, for MCP hosts)
    python run_server.py --http [port]  # streamable HTTP on 127.0.0.1 (testing, D-007)
    python run_server.py --stop         # stop a running --http server (D-023)
    python run_server.py --install-ffmpeg  # download FFmpeg if there is none (D-030)

MCP hosts point ``command`` at a Python interpreter and ``args`` at this file;
no packaging or installation is required (D-009).

D-023: the ``--http`` server records its own PID in ``video-editor/.server.pid``
before serving, and ``--stop`` force-kills that process tree with
``taskkill /F /T`` (uvicorn runs in this same process; any FFmpeg children go
with it). The stdio path used by MCP hosts writes no PID file.
"""

import os
import subprocess
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent / "video-editor" / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

# Project-level PID file (D-023). run_server.py sits at the repo root, one
# level above the video-editor project, so this resolves to
# video-editor/.server.pid — the same directory as project.PROJECT_ROOT.
# Resolved from __file__ so --stop works without importing the server package.
_PID_FILE = Path(__file__).resolve().parent / "video-editor" / ".server.pid"


def _write_pid_file() -> None:
    """Record this process's PID for ``--stop`` (best-effort, never fatal, D-023).

    The streamable-HTTP server (in-process uvicorn) runs in this very process,
    so its PID is the one ``--stop`` will kill. A failure to write the file
    must not take the server down: it only disables the convenience ``--stop``
    path, never serving itself.
    """
    try:
        _PID_FILE.write_text(f"{os.getpid()}\n", encoding="utf-8")
    except OSError as exc:
        print(
            f"[run_server] warning: could not write PID file {_PID_FILE}: {exc}",
            file=sys.stderr,
        )


def _remove_pid_file() -> None:
    """Best-effort removal of the PID file (graceful shutdown / startup failure)."""
    try:
        _PID_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def stop() -> int:
    """Stop a server started with ``--http`` (D-023). Returns a process exit code.

    Reads the recorded PID, then force-kills the whole process tree with
    ``taskkill /F /T`` so any FFmpeg children are terminated with the server.
    A missing PID file means no ``--http`` server is running; a process that
    is already gone leaves a stale PID file, which is cleaned up here. Both
    "nothing to stop" cases exit nonzero; a successful stop exits zero.
    """
    if not _PID_FILE.exists():
        print(f"No running server found (no PID file at {_PID_FILE}).")
        return 1

    try:
        pid = int(_PID_FILE.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        _remove_pid_file()
        print(f"Removed an unreadable PID file ({_PID_FILE}); no server stopped.")
        return 1

    result = subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)])
    if result.returncode == 0:
        _remove_pid_file()
        print(f"Stopped server (PID {pid}).")
        return 0

    # taskkill failed (e.g. exit 128, "process not found"): it was already dead.
    _remove_pid_file()
    print(
        f"No running server for PID {pid} (taskkill exit code {result.returncode}); "
        f"removed the stale PID file."
    )
    return 1


def main(argv: list[str]) -> int:
    if len(argv) > 1 and argv[1] == "--http":
        from video_editor.server import serve_http

        port = int(argv[2]) if len(argv) > 2 else 8765
        _write_pid_file()
        try:
            serve_http(port=port)
        finally:
            _remove_pid_file()
    elif len(argv) > 1 and argv[1] == "--stop":
        return stop()
    elif len(argv) > 1 and argv[1] == "--install-ffmpeg":
        from video_editor.ffmpeg_install import main as install_ffmpeg

        return install_ffmpeg()
    else:
        from video_editor.server import main as serve_stdio

        serve_stdio()

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
