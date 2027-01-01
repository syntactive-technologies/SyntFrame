"""``create_subtitles``: write an .srt file of what is said in a recording.

Speech is recognised on this computer by the optional package faster-whisper,
in a separate process (:mod:`.speech_worker`). This module turns the words it
finds into subtitles that are comfortable to read.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import sys
from pathlib import Path
from typing import Any, NamedTuple

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import asset_registry, config
from ..media import ffmpeg as runner
from .captions import _make_tmp_dir
from .common import (
    _SOUND_FROM_START,
    _probe_summary,
    _rel,
    _resolve_input,
    _resolve_output,
    _run_ffmpeg_or_raise,
)
from .subtitles import Cue, letters

# Name -> download size.
MODELS = {
    "tiny": "75 MB", "base": "145 MB", "small": "480 MB", "medium": "1.5 GB",
    "turbo": "1.6 GB", "large-v3": "3 GB",
}
_LINE_LENGTH = 42  # the usual limit for subtitles
_MAX_SECONDS = 6.0  # on screen
_MIN_SECONDS = 1.0
_LINGER = 0.4  # seconds after the last word
_PAUSE = 0.7  # a longer silence starts a new subtitle
_MAX_ENTRIES = 300  # in the answer, to keep it readable
_SENTENCE_END = tuple(".?!…。？！")
_CLAUSE_END = tuple(",;:，、；：") + _SENTENCE_END
# Languages written without spaces between words.
_UNSPACED = {"zh", "yue", "ja", "th", "lo", "my", "km", "bo"}


class Word(NamedTuple):
    start: float
    end: float
    text: str


def join_words(raw: list[list[Any]], language: str) -> list[Word]:
    """Words as they are written, with the space before each of them.

    The model sometimes splits a word; the parts have no space before them.
    """
    words: list[Word] = []
    for start, end, text in raw:
        if not text.strip():
            continue
        if words and text[0] != " " and language not in _UNSPACED:
            last = words[-1]
            words[-1] = Word(last.start, max(end, last.end), last.text + text.rstrip())
        else:
            words.append(Word(start, max(end, start), text.rstrip()))
    return words


def _text(words: list[Word]) -> str:
    return "".join(word.text for word in words).strip()


def wrap(words: list[Word], length: int, lines: int) -> str | None:
    """The words in at most *lines* lines, or None when they do not fit.

    Two lines are made about equally long.
    """
    text = _text(words)
    if len(text) <= length or len(words) == 1:
        return text
    if lines < 2:
        return None
    splits = [(_text(words[:i]), _text(words[i:])) for i in range(1, len(words))]
    longest, best = min((max(map(len, pair)), pair) for pair in splits)
    # A word longer than a line cannot be helped.
    if longest > max(length, *(len(word.text.strip()) for word in words)):
        return None
    return "\n".join(best)


def make_cues(
    words: list[Word], length: int, lines: int, duration: float
) -> list[Cue]:
    """Divide *words* over subtitles, preferably where a sentence or clause ends."""
    groups: list[list[Word]] = []
    group: list[Word] = []
    for word in words:
        if group:
            text = _text(group)
            if (
                word.start - group[-1].end > _PAUSE
                or (text.endswith(_SENTENCE_END) and len(text) > length / 2)
            ):
                groups.append(group)
                group = []
            elif (
                wrap([*group, word], length, lines) is None
                or word.end - group[0].start > _MAX_SECONDS
            ):
                cut = len(group)
                for index in range(len(group) - 1, len(group) // 3, -1):
                    if group[index - 1].text.endswith(_CLAUSE_END):
                        cut = index
                        break
                if wrap([*group[cut:], word], length, lines) is None:
                    cut = len(group)
                groups.append(group[:cut])
                group = group[cut:]
        group.append(word)
    if group:
        groups.append(group)

    cues = []
    for index, group in enumerate(groups):
        start = group[0].start
        limit = groups[index + 1][0].start if index + 1 < len(groups) else duration
        end = max(group[-1].end + _LINGER, start + _MIN_SECONDS)
        end = max(min(end, limit), start + 0.05)
        times = tuple(
            (letters(_text(group[:position])), word.start)
            for position, word in enumerate(group)
        )
        cues.append(Cue(start, end, wrap(group, length, lines) or _text(group), times))
    return cues


def _clock(seconds: float) -> str:
    total = round(seconds * 1000)
    return (
        f"{total // 3_600_000:02d}:{total // 60_000 % 60:02d}:"
        f"{total // 1000 % 60:02d},{total % 1000:03d}"
    )


def _timed_text(cue: Cue) -> str:
    """The text with the time in front of each word: <00:00:01,500>Hello."""
    times = dict(cue.words)
    result, count = "", 0
    for letter in cue.text:
        if not letter.isspace():
            if count in times:
                result += f"<{_clock(times[count])}>"
            count += 1
        result += letter
    return result


def format_srt(cues: list[Cue], word_times: bool = False) -> str:
    return "\n".join(
        f"{number}\n{_clock(cue.start)} --> {_clock(cue.end)}\n"
        f"{_timed_text(cue) if word_times else cue.text}\n"
        for number, cue in enumerate(cues, start=1)
    )


def _default_length(video: dict[str, Any] | None) -> int:
    """Letters that fit on a line of ``add_captions``, which has its own size."""
    if video is None:
        return _LINE_LENGTH
    width, height = video["width"], video["height"]
    size = max(min(width, height) / 18, 8)
    return max(min(int(width * 0.88 / (size * 0.55)), _LINE_LENGTH), 10)


def _recognise(
    source: Path, model: str, language: str | None
) -> dict[str, Any]:
    tmp_dir = _make_tmp_dir()
    try:
        sound, answer = tmp_dir / "sound.f32", tmp_dir / "words.json"
        _run_ffmpeg_or_raise([
            "-hide_banner", "-loglevel", "error", "-i", str(source),
            "-map", "0:a:0", "-af", _SOUND_FROM_START,
            "-ac", "1", "-ar", "16000", "-f", "f32le", str(sound),
        ])
        worker = Path(__file__).with_name("speech_worker.py")
        # -P: the modules next to the worker must not hide those of others.
        arguments = ["-P", str(worker), str(sound), str(answer), model]
        try:
            runner.run(
                sys.executable,
                [*arguments, *([language] if language else [])],
                timeout=config.get_edit_timeout(),
            )
        except config.ToolchainError as exc:
            raise ToolError(str(exc)) from exc
        except runner.FFmpegError as exc:
            raise ToolError(
                "speech recognition failed. The first use of a model needs "
                f"internet and {MODELS[model]} of disk space; long recordings "
                "need a smaller model or a higher VIDEO_EDITOR_EDIT_TIMEOUT. "
                + runner.error_message(exc)
            ) from exc
        return json.loads(answer.read_text(encoding="utf-8"))
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def register(server: MCPServer) -> None:
    """Register ``create_subtitles`` on *server*."""

    @server.tool(
        name="create_subtitles",
        title="Create subtitles",
        description=(
            "Recognise the speech in a video or audio file and write it as an "
            ".srt subtitle file in output/. Burn it in with add_captions "
            "(subtitle_file). Runs on this computer; nothing is uploaded. It "
            "needs the optional package faster-whisper, and the first use of "
            "a model downloads it. model: tiny, base, small (default), "
            "medium, turbo or large-v3; larger ones make fewer mistakes, but "
            "are slower. language is a code such as en, nl or de; without it "
            "the language is detected. line_length (10-80 letters) defaults "
            "to what fits the picture, at most 42; lines is 1 or 2 (default). "
            "word_times=true also writes the time of each word, for captions "
            "that highlight the word being said (add_captions, subtitle_style "
            "highlight_color); other players may show those times as text. "
            "Returns the language and the subtitles. Names and rare words are "
            "often wrong, so read the text and correct the file if needed. Do "
            "this after cutting and reframing, since the times and the line "
            "length depend on them. The input must live under input/footage/, "
            "input/resources/<category>/, or output/. output_name is a bare "
            "filename ending in .srt (default <stem>.srt) and is never "
            "overwritten."
        ),
    )
    def create_subtitles(
        input: str,
        language: str | None = None,
        model: str = "small",
        line_length: int | None = None,
        lines: int = 2,
        word_times: bool = False,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        if model not in MODELS:
            raise ToolError(f"model must be one of {', '.join(MODELS)}, got {model!r}")
        if language is not None and not re.fullmatch(r"[a-z]{2,3}", language):
            raise ToolError(
                f"language must be a code such as en, nl or de, got {language!r}"
            )
        if line_length is not None and not 10 <= line_length <= 80:
            raise ToolError(f"line_length must be between 10 and 80, got {line_length}")
        if lines not in (1, 2):
            raise ToolError(f"lines must be 1 or 2, got {lines}")
        resolved = _resolve_input(input)
        summary = _probe_summary(resolved)
        duration = summary["format"].get("duration_seconds")
        if not summary["audio"] or not duration:
            raise ToolError(f"{resolved.name} has no sound")
        out_path = _resolve_output(output_name, default=f"{resolved.stem}.srt")
        if out_path.suffix.lower() != ".srt":
            raise ToolError(f"output_name must end in .srt, got {out_path.name}")
        if importlib.util.find_spec("faster_whisper") is None:
            raise ToolError(
                "create_subtitles needs the optional package faster-whisper. "
                "Install the server as syntframe[speech], or in a checkout of "
                "the repository run, in the server's environment: python -m pip "
                "install -r requirements-speech.txt"
            )

        heard = _recognise(resolved, model, language)
        words = join_words(heard["words"], heard["language"])
        if not words:
            raise ToolError(f"no speech found in {resolved.name}")
        if line_length is None:
            line_length = _default_length(
                summary["video"][0] if summary["video"] else None
            )
        cues = make_cues(words, line_length, lines, duration)
        with out_path.open("x", encoding="utf-8", newline="\n") as file:
            file.write(format_srt(cues, word_times))
        asset_registry.register_render(out_path, [resolved], tool="create_subtitles")
        return {
            "input": _rel(resolved),
            "output": _rel(out_path),
            "language": heard["language"],
            "language_confidence": heard["confidence"],
            "model": model,
            "word_times": word_times,
            "subtitle_count": len(cues),
            "subtitles": [
                {"start": round(cue.start, 2), "end": round(cue.end, 2),
                 "text": cue.text}
                for cue in cues[:_MAX_ENTRIES]
            ],
            "truncated": len(cues) > _MAX_ENTRIES,
        }
