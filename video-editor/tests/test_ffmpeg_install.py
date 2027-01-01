"""``--install-ffmpeg`` with small stand-in archives (D-030); CI does a real one."""

from __future__ import annotations

import hashlib
import io
import tarfile
import zipfile
from pathlib import Path

import pytest

from video_editor import config, ffmpeg_install
from video_editor.ffmpeg_install import Build, InstallError
from video_editor.media.ffmpeg import FFmpegError

PROGRAMS = (config.exe_name("ffmpeg"), config.exe_name("ffprobe"))
MEMBERS = [f"build/bin/{name}" for name in PROGRAMS] + ["build/LICENSE.txt"]


@pytest.fixture
def offer(monkeypatch, tmp_path):
    """Offer an archive with *members* for download; return the install folder."""
    target = tmp_path / "data" / "ffmpeg"
    monkeypatch.setattr(config, "installed_dir", lambda: target)
    monkeypatch.setattr(config.shutil, "which", lambda name: None)
    monkeypatch.delenv(config.ENV_FFMPEG, raising=False)
    monkeypatch.delenv(config.ENV_FFPROBE, raising=False)
    monkeypatch.setattr(ffmpeg_install.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(ffmpeg_install.runner, "tool_version", lambda exe: "ok")

    def make(members=MEMBERS, *, kind="zip", sha256=None) -> Path:
        archive = tmp_path / f"build.{kind}"
        if kind == "zip":
            with zipfile.ZipFile(archive, "w") as bundle:
                for name in members:
                    bundle.writestr(name, name)
        else:
            with tarfile.open(archive, "w:xz") as bundle:
                for name in members:
                    info = tarfile.TarInfo(name)
                    info.size = len(name)
                    bundle.addfile(info, io.BytesIO(name.encode()))
        digest = sha256 or hashlib.sha256(archive.read_bytes()).hexdigest()
        build = Build(archive.as_uri(), digest, 1)
        monkeypatch.setattr(
            ffmpeg_install, "BUILDS", {(ffmpeg_install.sys.platform, "x64"): build}
        )
        return target

    return make


@pytest.mark.parametrize("kind", ["zip", "tar.xz"])
def test_install_keeps_only_what_is_needed(offer, kind) -> None:
    target = offer([*MEMBERS, "build/bin/ffplay", "../../evil"], kind=kind)
    assert ffmpeg_install.main() == 0
    assert sorted(p.name for p in target.iterdir()) == sorted([*PROGRAMS, "LICENSE.txt"])
    assert [p.name for p in target.parent.iterdir()] == ["ffmpeg"], "no leftovers"
    assert config.get_toolchain().ffmpeg == str(target / PROGRAMS[0])


def test_wrong_checksum_installs_nothing(offer, capsys) -> None:
    target = offer(sha256="0" * 64)
    assert ffmpeg_install.main() == 1
    assert "checksum" in capsys.readouterr().err
    assert list(target.parent.iterdir()) == []


def test_incomplete_or_unusable_build_keeps_the_old_one(offer, monkeypatch) -> None:
    target = offer(MEMBERS[:1])
    target.mkdir(parents=True)
    (target / "old").write_text("x")
    with pytest.raises(InstallError, match="missing in the download"):
        ffmpeg_install.install()

    def fail(exe: str) -> str:
        raise FFmpegError("no such loader")

    offer()
    monkeypatch.setattr(ffmpeg_install.runner, "tool_version", fail)
    with pytest.raises(InstallError, match="does not run on this system"):
        ffmpeg_install.install()
    assert [p.name for p in target.iterdir()] == ["old"]


def test_replaces_a_partial_install(offer) -> None:
    target = offer()
    target.mkdir(parents=True)
    (target / PROGRAMS[0]).write_text("only one of the two")
    assert ffmpeg_install.main() == 0
    assert len(list(target.iterdir())) == 3


def test_own_ffmpeg_comes_first(offer, monkeypatch, capsys) -> None:
    target = offer()
    ffmpeg_install.install()
    monkeypatch.setattr(config.shutil, "which", lambda name: f"/own/{name}")
    assert config.get_toolchain().ffmpeg == "/own/ffmpeg"
    monkeypatch.setattr(ffmpeg_install, "install", lambda: pytest.fail("downloaded"))
    assert ffmpeg_install.main() == 0
    assert "already there" in capsys.readouterr().out
    assert target.is_dir()


def test_wrong_setting_is_named(offer, monkeypatch, capsys) -> None:
    offer()
    monkeypatch.setenv(config.ENV_FFPROBE, "/not/here")
    assert ffmpeg_install.main() == 1
    assert config.ENV_FFPROBE in capsys.readouterr().err


def test_system_without_a_build(offer, monkeypatch) -> None:
    offer()
    monkeypatch.setattr(ffmpeg_install.platform, "machine", lambda: "riscv64")
    with pytest.raises(InstallError, match="no build for"):
        ffmpeg_install.install()
