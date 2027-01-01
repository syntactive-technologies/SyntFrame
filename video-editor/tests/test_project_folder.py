"""Where the server keeps its files, and the ``syntframe`` command (D-029)."""

from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from video_editor import __version__, project

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "video-editor" / "src"
INSTALLED = Path("/opt/env/lib/python3.13/site-packages/video_editor/project.py")


def _run(*arguments: str, home: Path, **extra: str) -> subprocess.CompletedProcess:
    """The command, with no input, so that a server stops right away."""
    env = {k: v for k, v in os.environ.items() if k != project.ENV_PROJECT}
    env |= {"PYTHONPATH": str(SRC), "HOME": str(home), "USERPROFILE": str(home), **extra}
    return subprocess.run(
        [sys.executable, "-m", "video_editor.cli", *arguments], env=env, cwd=home,
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=50,
    )


def test_checkout_keeps_its_folder(monkeypatch) -> None:
    monkeypatch.delenv(project.ENV_PROJECT, raising=False)
    module = SRC / "video_editor" / "project.py"
    assert project._find_root(module) == REPO / "video-editor"


@pytest.mark.parametrize("value", [None, "", "  "])
def test_installed_package_uses_home(monkeypatch, tmp_path, value) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    if value is None:
        monkeypatch.delenv(project.ENV_PROJECT, raising=False)
    else:
        monkeypatch.setenv(project.ENV_PROJECT, value)
    assert project._find_root(INSTALLED) == (tmp_path / "SyntFrame").resolve()


def test_environment_comes_first(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv(project.ENV_PROJECT, str(tmp_path / "a" / ".." / "films"))
    for module in (INSTALLED, SRC / "video_editor" / "project.py"):
        assert project._find_root(module) == (tmp_path / "films").resolve()


def test_command_makes_the_folder(tmp_path) -> None:
    done = _run("--project", "my films", home=tmp_path)
    assert done.returncode == 0, done.stderr
    assert done.stdout == "", "only JSON-RPC may go there"
    root = tmp_path / "my films"
    assert str(root.resolve()) in done.stderr
    assert (root / "input" / "footage").is_dir() and (root / "output").is_dir()


def test_option_wins_over_environment(tmp_path) -> None:
    done = _run("--project", "one", home=tmp_path, VIDEO_EDITOR_PROJECT="two")
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "one").is_dir() and not (tmp_path / "two").exists()


def test_version_and_mistakes(tmp_path) -> None:
    assert _run("--version", home=tmp_path).stdout.strip() == f"syntframe {__version__}"
    (tmp_path / "file").write_text("x")
    assert "not a folder" in _run("--project", "file", home=tmp_path).stderr
    assert "needs a folder" in _run("--project", "", home=tmp_path).stderr
    assert sorted(path.name for path in tmp_path.iterdir()) == ["file"]


def test_speech_extra_is_the_same_as_the_file() -> None:
    extras = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    lines = (REPO / "requirements-speech.txt").read_text(encoding="utf-8").splitlines()
    wanted = [line for line in lines if line and not line.startswith("#")]
    assert extras["project"]["optional-dependencies"]["speech"] == wanted
