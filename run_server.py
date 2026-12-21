"""Bootstrap script: make ``src/`` importable, then serve.

Usage:
    python run_server.py                # stdio (production, for MCP hosts)
    python run_server.py --http [port]  # streamable HTTP on 127.0.0.1 (testing, D-007)

MCP hosts point ``command`` at a Python interpreter and ``args`` at this file;
no packaging or installation is required (D-009).
"""

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent / "video-editor" / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))


def main(argv: list[str]) -> int:
    if len(argv) > 1 and argv[1] == "--http":
        from video_editor.server import serve_http

        port = int(argv[2]) if len(argv) > 2 else 8765
        serve_http(port=port)
    else:
        from video_editor.server import main as serve_stdio

        serve_stdio()

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))