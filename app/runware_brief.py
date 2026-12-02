"""Translate an approved studio brief into one billable Runware task."""

import math
from uuid import uuid4

from app.briefs import Brief, SECTION_TAG


def runware_duration(brief: Brief) -> int:
    seconds = brief.duration
    if seconds is None:
        if brief.instrumental:
            raise ValueError("Укажите длительность инструментала Runware от 30 до 300 секунд.")
        lines = sum(bool(SECTION_TAG.sub("", line).strip()) for line in brief.lyrics.split("\n"))
        # Two bars per vocal line plus eight for the intro and outro. BPM counts quarter notes.
        quarter_notes = {"2": 2, "3": 3, "4": 4, "6": 3}[brief.time]
        seconds = math.floor((2 * lines + 8) * quarter_notes * 60 / brief.bpm + 0.5)
    return min(300, max(30, seconds))


def runware_task(brief: dict, model: str) -> list[dict]:
    song = Brief.model_validate(brief)
    if not 2 <= len(song.style) <= 3000:
        raise ValueError("Для Runware описание стиля должно содержать от 2 до 3000 символов.")
    lyrics = "[Instrumental]" if song.instrumental else song.lyrics
    if not 10 <= len(lyrics) <= 3000:
        raise ValueError(f"В тексте песни {len(lyrics)} символов. Для Runware нужно от 10 до 3000, включая разметку и переносы строк.")
    return [{
        "taskType": "audioInference",
        "taskUUID": str(uuid4()),
        "model": model,
        "positivePrompt": song.style,
        "duration": runware_duration(song),
        "outputFormat": "FLAC",
        "includeCost": True,
        "settings": {
            "lyrics": lyrics,
            "bpm": song.bpm,
            "timeSignature": int(song.time),
            "vocalLanguage": "unknown" if song.instrumental else song.language,
        },
    }]
