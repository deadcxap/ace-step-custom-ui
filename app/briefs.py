import re
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, model_validator


Tempo = Annotated[int, Field(ge=60, le=180)]
MIN_DURATION = 10
MAX_DURATION = 600
MAX_LYRICS_LENGTH = 20000
Duration = Annotated[int, Field(ge=MIN_DURATION, le=MAX_DURATION)] | None
Meter = Literal["2", "3", "4", "6"]
SECTION_TAG = re.compile(r"\[[^\]\n]*\]")


def normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


Lyrics = Annotated[str, StringConstraints(strict=True, strip_whitespace=False, max_length=MAX_LYRICS_LENGTH),
                   AfterValidator(normalize_newlines)]


class EditableBrief(BaseModel):
    """Editable drafts may keep unsung lyrics or await newly written words."""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    style: str = Field(min_length=1, max_length=4000)
    bpm: Tempo
    time: Meter = "4"
    duration: Duration = None
    instrumental: bool = False
    lyrics: Lyrics
    language: Literal["ru", "en"]

    @model_validator(mode="before")
    @classmethod
    def infer_language(cls, values):
        if isinstance(values, dict) and "language" not in values:
            lyrics = values.get("lyrics")
            if isinstance(lyrics, str):
                words = SECTION_TAG.sub("", lyrics)
                russian = len(re.findall(r"[а-яё]", words, re.IGNORECASE))
                english = len(re.findall(r"[a-z]", words, re.IGNORECASE | re.ASCII))
                return {**values, "language": "ru" if russian > english else "en"}
        return values


class Brief(EditableBrief):
    @model_validator(mode="after")
    def require_vocal_lyrics(self):
        if not self.instrumental and not SECTION_TAG.sub("", self.lyrics).strip():
            raise ValueError("Для вокального трека нужен текст песни.")
        return self


class ModelReply(BaseModel):
    """Wire format, including the empty text fields in a moderation rejection."""

    model_config = ConfigDict(extra="forbid", strict=True)

    reject: bool
    instrumental: bool
    style: str
    bpm: Tempo
    time: Meter
    # Keep explicit requests intact so unsupported lengths get a useful error.
    duration: int | None
    lyrics: str

    @model_validator(mode="before")
    @classmethod
    def default_missing_meter(cls, values):
        # Keep time required in the provider schema, but accept an omitted meter.
        if isinstance(values, dict) and "time" not in values:
            return {**values, "time": "4"}
        return values
