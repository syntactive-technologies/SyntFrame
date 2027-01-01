"""The ``syntframe`` command of the installed package (D-029).

In a checkout of the repository, ``run_server.py`` does the same job.
"""

from __future__ import annotations

import argparse
import os

from . import __version__


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="syntframe",
        description="Video editing for AI agents. An MCP host starts this command "
        "and talks to it over standard input and output.",
    )
    parser.add_argument(
        "--project", metavar="FOLDER",
        help="folder for footage and finished videos, made when missing "
        "(default: $VIDEO_EDITOR_PROJECT, or SyntFrame in your home folder)",
    )
    parser.add_argument(
        "--http", metavar="PORT", type=int, nargs="?", const=8765,
        help="serve on http://127.0.0.1:PORT/mcp instead, for testing (default: 8765)",
    )
    parser.add_argument(
        "--install-ffmpeg", action="store_true",
        help="download FFmpeg for SyntFrame, if there is none yet, and stop",
    )
    parser.add_argument("--version", action="version", version=f"syntframe {__version__}")
    arguments = parser.parse_args(argv)

    if arguments.install_ffmpeg:
        from . import ffmpeg_install

        raise SystemExit(ffmpeg_install.main())
    if arguments.project is not None:
        if not arguments.project.strip():
            parser.error("--project needs a folder")
        os.environ["VIDEO_EDITOR_PROJECT"] = arguments.project
    # The folder is chosen when the server is imported, so only now.
    from . import project, server

    if project.PROJECT_ROOT.exists() and not project.PROJECT_ROOT.is_dir():
        parser.error(f"not a folder: {project.PROJECT_ROOT}")
    if arguments.http is not None:
        server.serve_http(port=arguments.http)
    else:
        server.main()


if __name__ == "__main__":
    main()
