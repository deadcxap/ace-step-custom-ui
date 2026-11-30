import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


Tempo = Annotated[int, Field(ge=60, le=180)]
Duration = Annotated[int, Field(ge=60, le=90)]
Meter = Literal["2", "3", "4", "6"]


class Brief(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    style: str = Field(min_length=1, max_length=4000)
    bpm: Tempo
    time: Meter = "4"
    duration: Duration
    lyrics: str = Field(min_length=1, max_length=20000)
    language: Literal["ru", "en"]

    @model_validator(mode="before")
    @classmethod
    def infer_language(cls, values):
        if isinstance(values, dict) and "language" not in values:
            lyrics = values.get("lyrics")
            if isinstance(lyrics, str):
                words = re.sub(r"\[[^\]\n]*\]", "", lyrics)
                russian = len(re.findall(r"[а-яё]", words, re.IGNORECASE))
                english = len(re.findall(r"[a-z]", words, re.IGNORECASE | re.ASCII))
                return {**values, "language": "ru" if russian > english else "en"}
        return values


class ModelReply(BaseModel):
    """Wire format, including the empty text fields in a moderation rejection."""

    model_config = ConfigDict(extra="forbid", strict=True)

    reject: bool
    style: str
    bpm: Tempo
    time: Meter
    duration: Duration
    lyrics: str

    @model_validator(mode="before")
    @classmethod
    def default_missing_meter(cls, values):
        # Keep time required in the provider schema, but accept an omitted meter.
        if isinstance(values, dict) and "time" not in values:
            return {**values, "time": "4"}
        return values
