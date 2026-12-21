"""Output management tools: delete_output and rename_output (in-process).

No media fixtures needed — both tools operate on plain files inside
output/. The files live under the isolated project tree that the conftest
session fixture patches in, so nothing touches the real output/ directory.
Run:
    venv\\Scripts\\python.exe -m pytest tests\\test_output_management.py
"""

from __future__ import annotations

from pathlib import Path

import pytest

from video_editor import project


def make_file(name: str, size: int = 64) -> Path:
    path = project.OUTPUT_DIR / name
    path.write_bytes(b"x" * size)
    return path


def test_rename_basic(call):
    src = make_file("om_src.mp4")
    out = call(
        "rename_output",
        {"name": "om_src.mp4", "new_name": "om_dst.mp4"},
    )
    dst = project.OUTPUT_DIR / "om_dst.mp4"
    assert (
        out
        == {
            "old_name": "om_src.mp4",
            "new_name": "om_dst.mp4",
            "path": "output/om_dst.mp4",
            "size_bytes": 64,
        }
        and dst.is_file()
        and not src.exists()
    ), out


def test_rename_missing_source(call_error):
    msg = call_error(
        "rename_output",
        {"name": "om_ghost.mp4", "new_name": "om_ghost2.mp4"},
    )
    assert "not an existing file" in msg, msg[:120]


def test_rename_target_exists(call_error):
    # Self-contained: the original script relied on om_dst.mp4 surviving
    # from the first check; create the files this check needs instead.
    make_file("om_dst.mp4")
    make_file("om_taken.mp4")
    msg = call_error(
        "rename_output",
        {"name": "om_dst.mp4", "new_name": "om_taken.mp4"},
    )
    assert "already exists" in msg, msg[:120]


def test_rename_same_name(call_error):
    # Self-contained: om_dst.mp4 is the source and must exist.
    make_file("om_dst.mp4")
    msg = call_error(
        "rename_output",
        {"name": "om_dst.mp4", "new_name": "om_dst.mp4"},
    )
    assert "same as the current name" in msg, msg[:120]


@pytest.mark.parametrize("bad", ["../om_escape.mp4", "sub/om_nested.mp4"])
def test_rename_bad_name(call_error, bad):
    # Self-contained: the source must exist so the bad-name rejection is the
    # failure exercised (the original check only required some error message).
    make_file("om_dst.mp4")
    msg = call_error(
        "rename_output",
        {"name": "om_dst.mp4", "new_name": bad},
    )
    assert msg, f"rename_output accepted bad name {bad!r}"


def test_delete_basic(call):
    victim = make_file("om_victim.mp4", size=128)
    out = call("delete_output", {"name": "om_victim.mp4"})
    assert (
        out
        == {
            "name": "om_victim.mp4",
            "path": "output/om_victim.mp4",
            "deleted_bytes": 128,
        }
        and not victim.exists()
    ), out


def test_delete_missing(call_error):
    msg = call_error("delete_output", {"name": "om_missing.mp4"})
    assert "not an existing file" in msg, msg[:120]


@pytest.mark.parametrize("bad", ["../om_escape.mp4", "sub\\om_nested.mp4"])
def test_delete_bad_name(call_error, bad):
    msg = call_error("delete_output", {"name": bad})
    assert msg, f"delete_output accepted bad name {bad!r}"