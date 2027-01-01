"""Recognise speech with faster-whisper; run by ``create_subtitles``.

This runs as a program of its own, so that the model's memory is freed
afterwards, and so that it can be stopped when it takes too long. It does not
import anything from this package.

Usage: speech_worker.py SOUND RESULT MODEL [LANGUAGE]
SOUND is raw 16 kHz mono 32-bit float audio; RESULT becomes a JSON file.
"""

from __future__ import annotations

import json
import os
import sys

# Before the import below: no usage statistics, and no login token.
os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
os.environ["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = "1"
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")


def load(name: str):
    from faster_whisper import WhisperModel

    # A graphics card needs extra libraries, and fails late without them.
    options = {"device": "cpu", "compute_type": "int8"}
    try:
        return WhisperModel(name, local_files_only=True, **options)
    except Exception:  # not downloaded yet, or not completely
        return WhisperModel(name, **options)


def main(sound: str, result: str, model: str, language: str | None = None) -> None:
    import numpy

    segments, info = load(model).transcribe(
        numpy.fromfile(sound, dtype="<f4"),
        language=language,
        word_timestamps=True,
        # Without these two, the model can invent or repeat sentences when
        # nobody speaks.
        vad_filter=True,
        condition_on_previous_text=False,
    )
    words = [
        [round(word.start, 3), round(word.end, 3), word.word]
        for segment in segments
        for word in segment.words or ()
    ]
    with open(result, "w", encoding="utf-8") as file:
        json.dump({
            "language": info.language,
            "confidence": round(info.language_probability, 2),
            "words": words,
        }, file)


if __name__ == "__main__":
    main(*sys.argv[1:])
