"""Path containment unit checks (D-005).

Run: pytest tests/test_path_safety.py
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from video_editor import project
from video_editor.project import (
    OutputExistsError,
    PathSafetyError,
    ensure_output_absent,
    resolve_chain_input,
    resolve_input_path,
    resolve_output_name,
)


def rejected(fn, *args, **kwargs) -> None:
    try:
        fn(*args, **kwargs)
    except PathSafetyError:
        return
    raise AssertionError("expected PathSafetyError, call succeeded")


def test_traversal_escape() -> None:
    rejected(resolve_input_path, "../venv/Scripts/python.exe")
    rejected(resolve_input_path, "../venv/Scripts/python.exe", must_exist=False)
    rejected(resolve_input_path, "input/../../Windows/win.ini", must_exist=False)


def test_absolute_outside() -> None:
    rejected(resolve_input_path, r"C:\Windows\win.ini")
    rejected(resolve_input_path, "D:\\other\\place\\x.mp4")


def test_input_ok() -> None:
    footage_dir = project.FOOTAGE_DIR
    p = resolve_input_path("input/footage/clip.mp4", must_exist=False)
    assert p == footage_dir / "clip.mp4", p
    p2 = resolve_input_path(str(footage_dir / "deep" / "clip.mp4"), must_exist=False)
    assert p2 == footage_dir / "deep" / "clip.mp4", p2
    p3 = resolve_input_path("input/resources/images/logo.png", must_exist=False)
    assert p3 == project.RESOURCES_DIR / "images" / "logo.png", p3


def test_input_layout_enforced() -> None:
    rejected(resolve_input_path, "input/notes.txt", must_exist=False)
    rejected(resolve_input_path, "input/resources/loose.png", must_exist=False)
    rejected(resolve_input_path, "output/x.mp4", must_exist=False)


def test_chain_input_ok() -> None:
    p = resolve_chain_input("output/prev.mp4", must_exist=False)
    assert p == project.OUTPUT_DIR / "prev.mp4", p
    p2 = resolve_chain_input("input/footage/clip.mp4", must_exist=False)
    assert p2 == project.FOOTAGE_DIR / "clip.mp4", p2


def test_chain_input_rejects() -> None:
    rejected(resolve_chain_input, "input/notes.txt", must_exist=False)
    rejected(resolve_chain_input, r"C:\Windows\win.ini")
    rejected(resolve_chain_input, "input/../../Windows/win.ini", must_exist=False)
    rejected(resolve_chain_input, "")


def test_missing_and_dirs() -> None:
    rejected(resolve_input_path, "input/footage/nope.mp4")
    rejected(resolve_input_path, "input/footage")  # directory, must_exist=True


def test_empty() -> None:
    rejected(resolve_input_path, "")
    rejected(resolve_input_path, "   ")
    rejected(resolve_output_name, "")
    rejected(resolve_output_name, "   ")


def _link_directory(link: Path, target: Path) -> None:
    """Link a directory: a junction on Windows, which needs no admin rights."""
    if os.name == "nt":
        # One string on purpose: list2cmdline escapes quotes in a way that
        # cmd.exe does not understand.
        subprocess.run(
            f'cmd.exe /c mklink /J "{link}" "{target}"',
            check=True, capture_output=True, timeout=30,
        )
    else:
        link.symlink_to(target, target_is_directory=True)


def test_symlink_escape(tmp_path: Path) -> None:
    (tmp_path / "secret.mp4").write_bytes(b"x")
    link = project.FOOTAGE_DIR / "___m2_link"
    _link_directory(link, tmp_path)
    try:
        # The file is reachable through the link, so only the containment
        # check can turn it down.
        assert (link / "secret.mp4").is_file()
        for resolve in (resolve_input_path, resolve_chain_input):
            with pytest.raises(PathSafetyError, match="escapes the project root"):
                resolve("input/footage/___m2_link/secret.mp4")
    finally:
        # Removes the link itself, never the directory it points to.
        os.rmdir(link) if os.name == "nt" else link.unlink()


def test_output_names() -> None:
    p = resolve_output_name("render.mp4")
    assert p == project.OUTPUT_DIR / "render.mp4", p
    p2 = resolve_output_name("  spaced name.mp4  ")
    assert p2 == project.OUTPUT_DIR / "spaced name.mp4", p2


def test_output_rejects() -> None:
    rejected(resolve_output_name, "../evil.mp4")
    rejected(resolve_output_name, "..\\evil.mp4")
    rejected(resolve_output_name, "sub/dir.mp4")
    rejected(resolve_output_name, "sub\\dir.mp4")
    rejected(resolve_output_name, "C:x.mp4")
    rejected(resolve_output_name, r"\\server\share\x.mp4")
    rejected(resolve_output_name, "a\x00b.mp4")
    rejected(resolve_output_name, ".")
    rejected(resolve_output_name, "..")


def test_no_overwrite() -> None:
    victim = project.OUTPUT_DIR / "___m2_exists.tmp"
    assert not victim.exists(), f"precondition: {victim} must not pre-exist"
    ensure_output_absent(victim)  # must not raise
    victim.write_bytes(b"x")
    try:
        with pytest.raises(OutputExistsError):
            ensure_output_absent(victim)
    finally:
        victim.unlink(missing_ok=True)