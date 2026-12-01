"""Global presentation and catalog preferences served to all studios."""

import base64
import binascii
import io
import json
import logging
import os
from typing import Annotated, Literal

from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, ValidationError

from app.briefs import Meter, Tempo
from app.song_catalog import song_catalog


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Example = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
Prompt = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
HexColor = Annotated[str, StringConstraints(pattern=r"^#[0-9A-Fa-f]{6}$", to_lower=True)]


class Preset(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: Name
    prompt: Prompt
    bpm: Tempo
    time: Meter


class Group(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: Name
    presets: list[Preset] = Field(min_length=1, max_length=100)


class Styles(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    vocal: list[Group] = Field(max_length=50)
    instrumental: list[Group] = Field(max_length=50)


SCHEMAS = {
    "PROJECT_NAME": TypeAdapter(Name),
    "PROJECT_CAPTION": TypeAdapter(Annotated[str, StringConstraints(strip_whitespace=True, max_length=240)]),
    "THEME": TypeAdapter(Literal["light", "dark", "system"]),
    "ACCENT_COLOR_LIGHT": TypeAdapter(HexColor),
    "ACCENT_COLOR_DARK": TypeAdapter(HexColor),
    "REQUEST_EXAMPLES": TypeAdapter(Annotated[list[Example], Field(max_length=256)]),
    "STYLE_CATALOG": TypeAdapter(Styles),
}
PRESENTATION_KEYS = {*SCHEMAS, "PROJECT_LOGO"}
LOGO_BYTES = 512 * 1024
LOGO_FORMATS = {"data:image/png;base64": "PNG", "data:image/jpeg;base64": "JPEG", "data:image/webp;base64": "WEBP"}


def validate_logo(value):
    if not isinstance(value, str) or len(value) > 4 * ((LOGO_BYTES + 2) // 3) + 32:
        raise ValueError("Логотип должен быть изображением размером до 512 КиБ.")
    prefix, _, data = value.partition(",")
    try:
        if prefix not in LOGO_FORMATS:
            raise ValueError
        raw = base64.b64decode(data, validate=True)
        if len(raw) > LOGO_BYTES:
            raise ValueError
        with Image.open(io.BytesIO(raw), formats=[LOGO_FORMATS[prefix]]) as picture:
            if max(picture.size) > 2048 or getattr(picture, "n_frames", 1) != 1:
                raise ValueError
            picture.verify()
        with Image.open(io.BytesIO(raw), formats=[LOGO_FORMATS[prefix]]) as picture:
            picture.load()
    except (ValueError, binascii.Error, OSError, SyntaxError, UnidentifiedImageError, Image.DecompressionBombError):
        raise ValueError("Выберите PNG, JPEG или WebP до 512 КиБ и 2048 пикселей по каждой стороне.") from None
    return value


def validate_field(key, value):
    if key == "PROJECT_LOGO":
        return validate_logo(value)
    try:
        adapter = SCHEMAS[key]
        return adapter.dump_python(adapter.validate_python(value, strict=True))
    except ValidationError:
        raise ValueError(f"Проверьте значение настройки {key}.") from None


def luminance(rgb):
    channels = [channel / 255 for channel in rgb]
    r, g, b = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in channels]
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def accent_palette(color, *, dark):
    rgb = bytes.fromhex(color[1:])
    lightness = luminance(rgb)
    ink = "#000000" if (lightness + 0.05) / 0.05 >= 1.05 / (lightness + 0.05) else "#ffffff"
    # Keep the chosen fill. Small text and focus rings also need contrast against the studio surface.
    surface = luminance((48, 54, 50) if dark else (244, 244, 239))
    pole = 255 if dark else 0
    for step in range(11):
        shade = bytes(round(c + (pole - c) * step / 10) for c in rgb)
        low, high = sorted((luminance(shade), surface))
        if (high + 0.05) / (low + 0.05) >= 4.5:
            break
    return {"color": color, "ink": ink, "detail": "#" + shade.hex()}


class Presentation:
    def __init__(self, store):
        self.store = store
        catalog = song_catalog()
        self.defaults = {"THEME": "dark", "ACCENT_COLOR_LIGHT": "#945000", "ACCENT_COLOR_DARK": "#ffbd68",
                         "PROJECT_NAME": "ACE-Step Studio", "PROJECT_CAPTION": "",
                         "PROJECT_LOGO": None, "REQUEST_EXAMPLES": catalog["examples"], "STYLE_CATALOG": catalog["styles"]}
        self.external = {}
        for key in PRESENTATION_KEYS:
            raw = os.getenv(key)
            if raw:
                try:
                    value = json.loads(raw) if key in {"REQUEST_EXAMPLES", "STYLE_CATALOG"} else raw
                    self.external[key] = validate_field(key, value)
                except (ValueError, RecursionError):
                    self.external[key] = self.defaults[key]
                    logging.getLogger("uvicorn.error.panel").warning(
                        "Проверьте %s в окружении. Для этой настройки используется стандартное значение.", key)
        with self.store.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS global_override(name TEXT PRIMARY KEY, value TEXT NOT NULL)")

    def read(self, keys=None):
        keys = tuple(self.defaults if keys is None else keys)
        with self.store.connect() as db:
            rows = db.execute("SELECT name, value FROM global_override WHERE name IN ("
                              + ",".join("?" for _ in keys) + ")", keys)
            overrides = {name: json.loads(value) for name, value in rows}
        values = {key: overrides.get(key, self.external.get(key, self.defaults[key])) for key in keys}
        fields = {}
        for key in keys:
            source = "override" if key in overrides else "external" if key in self.external else "default"
            fields[key] = {"source": source, "value": values[key] if source != "external" else None}
        return fields, values

    def branding(self):
        _, values = self.read(("THEME", "PROJECT_NAME", "PROJECT_CAPTION", "PROJECT_LOGO",
                               "ACCENT_COLOR_LIGHT", "ACCENT_COLOR_DARK"))
        return {"theme": values["THEME"], "name": values["PROJECT_NAME"], "caption": values["PROJECT_CAPTION"],
                "accent_light": accent_palette(values["ACCENT_COLOR_LIGHT"], dark=False),
                "accent_dark": accent_palette(values["ACCENT_COLOR_DARK"], dark=True),
                "logo": values["PROJECT_LOGO"]}

    def catalog(self):
        _, values = self.read(("REQUEST_EXAMPLES", "STYLE_CATALOG"))
        return {"examples": values["REQUEST_EXAMPLES"], "styles": values["STYLE_CATALOG"]}

    @staticmethod
    def persist(db, changes):
        for key, value in changes.items():
            if value is None:
                db.execute("DELETE FROM global_override WHERE name=?", (key,))
            else:
                db.execute("INSERT INTO global_override(name,value) VALUES (?,?) "
                           "ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                           (key, json.dumps(value, ensure_ascii=False)))
