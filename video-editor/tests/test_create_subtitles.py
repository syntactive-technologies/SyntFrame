"""Tests for ``create_subtitles``.

A stand-in for the faster-whisper package answers with fixed words, so the
tests need neither the package nor a model.
"""

from __future__ import annotations

import importlib.util
import json

import pytest

from video_editor import project
from video_editor.tools import speech, subtitles

F = "input/footage/___sp_"
CLIP, TALL, MUTE, SOUND = f"{F}clip.mp4", f"{F}tall.mp4", f"{F}mute.mp4", f"{F}s.wav"

FAKE = '''
import json, os
from types import SimpleNamespace as N

class WhisperModel:
    def __init__(self, name, device, compute_type, local_files_only=False):
        if local_files_only and os.environ.get("FAKE_DOWNLOAD"):
            raise RuntimeError("not here yet")
        if name == "tiny":
            raise RuntimeError("no connection to the model server")
        self.name = name

    def transcribe(self, sound, language, **options):
        words = json.loads(os.environ["FAKE_WORDS"])
        # The first sound must arrive at the time it has in the file.
        heard = next((i for i, v in enumerate(sound) if abs(v) > 0.05), 0) / 16000
        words = [N(start=s + heard, end=e + heard, word=w) for s, e, w in words]
        info = N(language=language or "en", language_probability=0.987)
        return iter([N(words=words), N(words=None)]), info
'''
WORDS = [[0.0, 0.4, " Hello"], [0.4, 0.8, " there,"], [0.8, 1.0, " world."],
         [2.0, 2.4, " Second"], [2.4, 2.8, " one"]]


@pytest.fixture(scope="module", autouse=True)
def clips(media) -> None:
    def make(name, size, *sound):
        media.generate(
            ["-f", "lavfi", "-i", f"color=gray:s={size}:r=25:d=4", *sound,
             "-c:v", "libx264", "-c:a", "aac"],
            dest="footage", name=name, timeout=60,
        )

    tone = ["-itsoffset", "1", "-f", "lavfi", "-i", "sine=440:d=3"]
    make("___sp_clip.mp4", "640x360", *tone)
    make("___sp_tall.mp4", "360x640", *tone)
    make("___sp_mute.mp4", "640x360")
    media.generate(["-f", "lavfi", "-i", "sine=440:d=4"], dest="footage",
                   name="___sp_s.wav", timeout=60)


@pytest.fixture(autouse=True)
def recogniser(tmp_path, monkeypatch):
    (tmp_path / "faster_whisper.py").write_text(FAKE, encoding="utf-8")
    # Only fromfile is needed, so the tests do not need numpy either.
    (tmp_path / "numpy.py").write_text(
        "import array\n"
        "def fromfile(path, dtype):\n"
        "    data = array.array('f')\n"
        "    data.frombytes(open(path, 'rb').read())\n"
        "    return data\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.setenv("FAKE_WORDS", json.dumps(WORDS))
    yield
    for path in project.OUTPUT_DIR.glob("___sp_*.srt"):
        path.unlink()


def test_writes_a_file_that_add_captions_reads(call) -> None:
    payload = call("create_subtitles", {"input": CLIP})
    assert payload["output"] == "output/___sp_clip.srt"
    assert (payload["language"], payload["language_confidence"]) == ("en", 0.99)
    cues = subtitles.read_srt(project.PROJECT_ROOT / payload["output"])
    assert [cue.text for cue in cues] == ["Hello there, world.", "Second one"]
    # The sound starts one second after the picture.
    assert cues[0].start == pytest.approx(1.0, abs=0.05)
    assert cues[1].start == pytest.approx(3.0, abs=0.05)
    assert cues[1].end <= 4.05
    assert payload["subtitles"][1]["text"] == "Second one"
    burned = call("add_captions", {"input": CLIP, "subtitle_file": payload["output"],
                                   "output_name": "___sp_burned.mp4"})
    assert burned["caption_count"] == 2


def test_word_times(call) -> None:
    payload = call("create_subtitles", {"input": CLIP, "word_times": True})
    assert payload["subtitles"][0]["text"] == "Hello there, world."
    path = project.PROJECT_ROOT / payload["output"]
    assert path.read_text(encoding="utf-8").count("<00:00:0") == 5
    first, second = subtitles.read_srt(path)
    assert first.text == "Hello there, world."
    assert [count for count, _ in first.words] == [0, 5, 11]
    assert [time for _, time in first.words] == pytest.approx([1, 1.4, 1.8], abs=0.05)
    assert [time for _, time in second.words] == pytest.approx([3, 3.4], abs=0.05)


def test_first_use_downloads_the_model(call, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_DOWNLOAD", "1")
    payload = call("create_subtitles", {"input": SOUND, "language": "nl",
                                        "model": "base"})
    assert payload["language"] == "nl"
    assert payload["model"] == "base"


def test_line_length_follows_the_picture(call, monkeypatch) -> None:
    text = "these are quite a few words that go on for a while and then some more"
    words = [[i * 0.15, i * 0.15 + 0.1, f" {w}"] for i, w in enumerate(text.split())]
    monkeypatch.setenv("FAKE_WORDS", json.dumps(words))
    longest = {}
    for clip in (CLIP, TALL):
        found = call("create_subtitles", {"input": clip})["subtitles"]
        assert " ".join(c["text"].replace("\n", " ") for c in found) == text
        longest[clip] = max(len(line) for c in found for line in c["text"].split("\n"))
    assert 28 < longest[CLIP] <= 42
    assert longest[TALL] <= 28


def _words(text: str, step: float = 0.3) -> list[speech.Word]:
    return [speech.Word(i * step, (i + 1) * step, f" {word}")
            for i, word in enumerate(text.split())]


def test_breaks_at_sentences_and_clauses() -> None:
    words = _words(
        "The first sentence is about this long. Then another one begins here, "
        "and it goes on for a good while after that."
    )
    cues = speech.make_cues(words, 30, 2, 60)
    assert [cue.text for cue in cues] == [
        "The first sentence\nis about this long.",
        "Then another one begins here,",
        "and it goes on for a\ngood while after that.",
    ]
    for cue, following in zip(cues, cues[1:]):
        assert cue.end <= following.start


@pytest.mark.parametrize("lines", [1, 2])
def test_limits_hold_for_any_text(lines) -> None:
    words = _words("a bb ccc dddd eeeee, ffffff. " * 40 + "x" * 50 + " end", 0.2)
    cues = speech.make_cues(words, 20, lines, 1000)
    assert " ".join(cue.text.replace("\n", " ") for cue in cues) == " ".join(
        word.text.strip() for word in words
    )
    for cue in cues:
        assert cue.text.count("\n") < lines
        assert cue.end > cue.start
        if "xxx" not in cue.text:
            assert max(map(len, cue.text.split("\n"))) <= 20


def test_split_words_are_joined_and_unspaced_languages_are_not() -> None:
    raw = [[0, 1, " seventy"], [1, 2, "-five"], [2, 3, " "], [3, 4, " percent"]]
    assert [word.text for word in speech.join_words(raw, "en")] == [
        " seventy-five", " percent"
    ]
    assert len(speech.join_words([[0, 1, "日本"], [1, 2, "語"]], "ja")) == 2


def test_times_are_written_exactly(tmp_path) -> None:
    cues = [subtitles.Cue(0.0, 1.9996, "One"), subtitles.Cue(3661.25, 3662.0, "42\n7")]
    path = tmp_path / "x.srt"
    path.write_text(speech.format_srt(cues), encoding="utf-8")
    assert subtitles.read_srt(path) == [
        subtitles.Cue(0.0, 2.0, "One"), subtitles.Cue(3661.25, 3662.0, "42\n7")
    ]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"model": "huge"}, "model must be one of tiny, base"),
        ({"language": "English"}, "language must be a code"),
        ({"line_length": 5}, "line_length must be between"),
        ({"lines": 3}, "lines must be 1 or 2"),
        ({"output_name": "___sp_x.txt"}, "must end in .srt"),
        ({"input": MUTE}, "has no sound"),
        ({"model": "tiny", "input": SOUND}, "no connection to the model server"),
    ],
)
def test_rejected(call_error, arguments, message) -> None:
    assert message in call_error("create_subtitles", {"input": CLIP, **arguments})


def test_no_speech(call_error, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_WORDS", "[]")
    assert "no speech found" in call_error("create_subtitles", {"input": CLIP})
    assert not (project.OUTPUT_DIR / "___sp_clip.srt").exists()


def test_missing_package(call_error, monkeypatch) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    message = call_error("create_subtitles", {"input": CLIP})
    assert "requirements-speech.txt" in message
