"""Path containment unit checks (D-005).

Run: venv\\Scripts\\python.exe tests\\test_path_safety.py
Exits 0 when all checks pass, 1 otherwise. No pytest dependency.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR.parent / "src"))

from video_editor import project
from video_editor.project import (
    FOOTAGE_DIR,
    OUTPUT_DIR,
    OutputExistsError,
    PathSafetyError,
    ensure_output_absent,
    resolve_input_path,
    resolve_output_name,
)

RESULTS: list[tuple[str, str, str]] = []  # (name, status, detail)


def record(name: str, fn) -> None:
    try:
        detail = fn()
    except AssertionError as exc:
        RESULTS.append((name, "FAIL", str(exc)))
        return
    except Exception as exc:  # noqa: BLE001 - test harness
        RESULTS.append((name, "FAIL", f"unexpected {type(exc).__name__}: {exc}"))
        return
    RESULTS.append((name, "PASS", detail or ""))


def rejected(fn, *args, **kwargs) -> None:
    try:
        fn(*args, **kwargs)
    except PathSafetyError:
        return
    raise AssertionError("expected PathSafetyError, call succeeded")


def check_traversal_escape() -> str:
    rejected(resolve_input_path, "../venv/Scripts/python.exe")
    rejected(resolve_input_path, "../venv/Scripts/python.exe", must_exist=False)
    rejected(resolve_input_path, "input/../../Windows/win.ini", must_exist=False)
    return "dot-dot escapes rejected"


def check_absolute_outside() -> str:
    rejected(resolve_input_path, r"C:\Windows\win.ini")
    rejected(resolve_input_path, "D:\\other\\place\\x.mp4")
    return "absolute paths outside root rejected"


def check_input_ok() -> str:
    p = resolve_input_path("input/footage/clip.mp4", must_exist=False)
    assert p == FOOTAGE_DIR / "clip.mp4", p
    p2 = resolve_input_path(str(FOOTAGE_DIR / "deep" / "clip.mp4"), must_exist=False)
    assert p2 == FOOTAGE_DIR / "deep" / "clip.mp4", p2
    p3 = resolve_input_path("input/resources/images/logo.png", must_exist=False)
    assert p3 == project.RESOURCES_DIR / "images" / "logo.png", p3
    return "valid input paths accepted"


def check_input_layout_enforced() -> str:
    rejected(resolve_input_path, "input/notes.txt", must_exist=False)
    rejected(resolve_input_path, "input/resources/loose.png", must_exist=False)
    rejected(resolve_input_path, "output/x.mp4", must_exist=False)
    return "paths outside footage/resources-categories rejected"


def check_missing_and_dirs() -> str:
    rejected(resolve_input_path, "input/footage/nope.mp4")
    rejected(resolve_input_path, "input/footage")  # directory, must_exist=True
    return "missing files and directories rejected"


def check_empty() -> str:
    rejected(resolve_input_path, "")
    rejected(resolve_input_path, "   ")
    rejected(resolve_output_name, "")
    rejected(resolve_output_name, "   ")
    return "empty names rejected"


def check_symlink_escape() -> str:
    link = FOOTAGE_DIR / "___m2_junction"
    target = r"C:\Windows"
    if link.is_junction():
        os.rmdir(link)
    elif link.exists():
        return "SKIPPED (path occupied by non-junction)"
    try:
        proc = subprocess.run(
            ["cmd.exe", "/c", "mklink", "/J", f'"{link}"', f'"{target}"'],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
    except OSError:
        return "SKIPPED (could not run mklink)"
    if proc.returncode != 0 or not link.exists():
        return "SKIPPED (mklink failed)"
    try:
        rejected(
            resolve_input_path,
            "input/footage/___m2_junction/win.ini",
            must_exist=False,
        )
        return "junction escape rejected"
    finally:
        os.rmdir(link)


def check_output_names() -> str:
    p = resolve_output_name("render.mp4")
    assert p == OUTPUT_DIR / "render.mp4", p
    p2 = resolve_output_name("  spaced name.mp4  ")
    assert p2 == OUTPUT_DIR / "spaced name.mp4", p2
    return "bare filenames accepted"


def check_output_rejects() -> str:
    rejected(resolve_output_name, "../evil.mp4")
    rejected(resolve_output_name, "..\\evil.mp4")
    rejected(resolve_output_name, "sub/dir.mp4")
    rejected(resolve_output_name, "sub\\dir.mp4")
    rejected(resolve_output_name, "C:x.mp4")
    rejected(resolve_output_name, r"\\server\share\x.mp4")
    rejected(resolve_output_name, "a\x00b.mp4")
    rejected(resolve_output_name, ".")
    rejected(resolve_output_name, "..")
    return "traversal/separators/drives/null rejected"


def check_no_overwrite() -> str:
    victim = OUTPUT_DIR / "___m2_exists.tmp"
    assert not victim.exists()
    ensure_output_absent(victim)  # must not raise
    victim.write_bytes(b"x")
    try:
        try:
            ensure_output_absent(victim)
        except OutputExistsError:
            pass
        else:
            raise AssertionError("expected OutputExistsError")
    finally:
        victim.unlink(missing_ok=True)
    return "existing outputs refuse overwrite"


def main() -> int:
    for name, fn in [
        ("traversal_escape", check_traversal_escape),
        ("absolute_outside", check_absolute_outside),
        ("input_ok", check_input_ok),
        ("input_layout_enforced", check_input_layout_enforced),
        ("missing_and_dirs", check_missing_and_dirs),
        ("empty_names", check_empty),
        ("symlink_escape", check_symlink_escape),
        ("output_names_ok", check_output_names),
        ("output_rejects", check_output_rejects),
        ("no_overwrite", check_no_overwrite),
    ]:
        record(name, fn)

    width = max(len(name) for name, _, _ in RESULTS)
    failures = 0
    for name, status, detail in RESULTS:
        line = f"{name.ljust(width)}  {status}"
        if detail:
            line += f"  ({detail})"
        print(line)
        if status == "FAIL":
            failures += 1
    print(f"\n{len(RESULTS) - failures}/{len(RESULTS)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
