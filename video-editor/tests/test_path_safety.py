"""Path containment unit checks (D-005).

Run: pytest tests/test_path_safety.py
"""

from __future__ import annotations

import os
import subprocess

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


def test_symlink_escape() -> None:
    link = project.FOOTAGE_DIR / "___m2_junction"
    target = r"C:\Windows"
    if link.is_junction():
        os.rmdir(link)
    elif link.exists():
        pytest.skip("path occupied by non-junction")
    try:
        proc = subprocess.run(
            ["cmd.exe", "/c", "mklink", "/J", f'"{link}"', f'"{target}"'],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
    except OSError:
        pytest.skip("could not run mklink")
    if proc.returncode != 0 or not link.exists():
        pytest.skip("mklink failed")
    try:
        rejected(
            resolve_input_path,
            "input/footage/___m2_junction/win.ini",
            must_exist=False,
        )
    finally:
        os.rmdir(link)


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