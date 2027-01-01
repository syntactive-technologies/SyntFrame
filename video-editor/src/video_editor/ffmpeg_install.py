"""``--install-ffmpeg``: download a fixed FFmpeg build when asked (D-030).

Only for people without an FFmpeg of their own. The server never calls this by
itself. The build goes into :func:`config.installed_dir`, outside the project
folder, so no tool can write to it. It needs no admin rights and leaves PATH
alone.
"""

from __future__ import annotations

import hashlib
import os
import platform
import shutil
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import IO

from . import config
from .media import ffmpeg as runner


class InstallError(RuntimeError):
    """FFmpeg could not be installed."""


@dataclass(frozen=True)
class Build:
    url: str
    sha256: str
    megabytes: int


# The last build of a month is kept for two years; the daily ones for 14 days.
# So when updating, take the last one of a month, and its published checksums.
_BASE = (
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/"
    "autobuild-2026-12-31-12-43/ffmpeg-n9.1-70-g8012bd6348-"
)
BUILDS: dict[tuple[str, str], Build] = {
    ("win32", "x64"): Build(
        _BASE + "win64-gpl-9.1.zip",
        "ba936c68e91db64e31774f1f01d91d205dbeb9f9832efd32d587ff6d71af009c", 206,
    ),
    ("win32", "arm64"): Build(
        _BASE + "winarm64-gpl-9.1.zip",
        "a9dcfc11141ed88472cd420fc24c48f77ed21f3696a9f7cb732b156984d8bb26", 145,
    ),
    ("linux", "x64"): Build(
        _BASE + "linux64-gpl-9.1.tar.xz",
        "ccf33a202987e869a76ae369baf12e5d98d4f585086f460f8980ce51e51e9943", 65,
    ),
    ("linux", "arm64"): Build(
        _BASE + "linuxarm64-gpl-9.1.tar.xz",
        "90db90eeb38bb8b73bf41649ad4fa115882515e9ae2a7901d6bb6c32da9fdf27", 54,
    ),
}
_MACHINES = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}


def main() -> int:
    """Install FFmpeg unless there is one already; return the exit code."""
    try:
        try:
            found = config.get_toolchain()
        except config.ToolchainError:
            _refuse_broken_override()
        else:
            print(f"FFmpeg is already there, nothing to do: {found.ffmpeg}")
            return 0
        print(f"FFmpeg is ready: {install()}")
    except InstallError as exc:
        print(f"FFmpeg was not installed: {exc}", file=sys.stderr)
        return 1
    return 0


def _refuse_broken_override() -> None:
    """A wrong path in the environment would still win over a new install."""
    for name in (config.ENV_FFMPEG, config.ENV_FFPROBE):
        value = os.environ.get(name)
        if value and not Path(value).is_file():
            raise InstallError(
                f"{name} is set to {value!r}, which does not exist. Correct or "
                "remove that setting first"
            )


def install() -> Path:
    """Download, verify, unpack and try the build; return its folder."""
    machine = _MACHINES.get(platform.machine().lower(), "")
    build = BUILDS.get((sys.platform, machine))
    if build is None:
        raise InstallError(
            f"there is no build for {sys.platform} on {platform.machine()}. "
            f"Install it yourself: {config.system_install_command()}"
        )
    target = config.installed_dir()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        # Next to the target, so that the finished folder only has to be renamed.
        with tempfile.TemporaryDirectory(
            dir=target.parent, prefix="ffmpeg-", ignore_cleanup_errors=True
        ) as work:
            archive = Path(work) / build.url.rsplit("/", 1)[-1]
            _download(build, archive)
            fresh = Path(work) / "new"
            fresh.mkdir()
            _unpack(archive, fresh)
            _try_out(fresh)
            if target.exists():
                target.rename(Path(work) / "old")
            fresh.rename(target)
    except (OSError, EOFError, zipfile.BadZipFile, tarfile.TarError) as exc:
        raise InstallError(str(exc)) from exc
    return target


def _download(build: Build, archive: Path) -> None:
    print(f"Downloading FFmpeg ({build.megabytes} MB) from {build.url}", flush=True)
    digest = hashlib.sha256()
    done, shown = 0, 0
    with urllib.request.urlopen(build.url, timeout=60) as source, archive.open("wb") as out:
        while chunk := source.read(1 << 20):
            out.write(chunk)
            digest.update(chunk)
            done += len(chunk)
            percent = min(100, done // (build.megabytes * 10_000))
            if percent >= shown + 20:
                shown = percent
                print(f"  {percent}%", flush=True)
    if digest.hexdigest() != build.sha256:
        raise InstallError("the download is damaged or changed (wrong checksum)")


def _unpack(archive: Path, folder: Path) -> None:
    """Write the two programs and the licence, and nothing else, to *folder*."""
    wanted = {config.exe_name("ffmpeg"), config.exe_name("ffprobe"), "LICENSE.txt"}

    def write(member: str, source: IO[bytes]) -> None:
        name = PurePosixPath(member).name
        with (folder / name).open("wb") as out:
            shutil.copyfileobj(source, out, 1 << 20)
        (folder / name).chmod(0o644 if name == "LICENSE.txt" else 0o755)
        wanted.discard(name)

    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as bundle:
            for info in bundle.infolist():
                if PurePosixPath(info.filename).name in wanted and not info.is_dir():
                    with bundle.open(info) as source:
                        write(info.filename, source)
    else:
        with tarfile.open(archive, "r:xz") as bundle:
            for member in bundle:
                if PurePosixPath(member.name).name in wanted and member.isfile():
                    write(member.name, bundle.extractfile(member))
    if wanted:
        raise InstallError(f"missing in the download: {', '.join(sorted(wanted))}")


def _try_out(folder: Path) -> None:
    for name in ("ffmpeg", "ffprobe"):
        try:
            runner.tool_version(str(folder / config.exe_name(name)))
        except runner.FFmpegError as exc:
            raise InstallError(
                f"the build does not run on this system ({exc}). "
                f"Install it yourself: {config.system_install_command()}"
            ) from exc
