"""Read the reviewed request examples and music styles for the panel."""

import re
from functools import cache
from pathlib import Path

from pydantic import TypeAdapter

from app.briefs import Tempo


CATALOG_DIR = Path(__file__).resolve().parent.parent / "docs" / "v1.5.0"
MODES = {"## С вокалом": "vocal", "## Без вокала": "instrumental"}


@cache
def song_catalog() -> dict:
    examples = (CATALOG_DIR / "request-examples.txt").read_text(encoding="utf-8").splitlines()
    styles = {"vocal": [], "instrumental": []}
    tempo = TypeAdapter(Tempo)
    mode = group = None
    for line in (CATALOG_DIR / "style-presets.md").read_text(encoding="utf-8").splitlines():
        if line in MODES:
            mode = MODES[line]
            group = None
        elif line.startswith("### "):
            group = {"name": line[4:], "presets": []}
            styles[mode].append(group)
        elif line.startswith("- "):
            preset = re.fullmatch(r"- \*\*(.+?)\*\* \(([0-9]+) BPM, ([234]/4|6/8)\) — `([^`]+)`", line)
            if group is None or preset is None:
                raise ValueError(f"Invalid entry in style-presets.md: {line}")
            name, bpm, meter, prompt = preset.groups()
            group["presets"].append({"name": name, "prompt": prompt, "bpm": tempo.validate_python(bpm),
                                     "time": meter.split("/")[0]})
    return {"examples": [line.strip() for line in examples if line.strip()], "styles": styles}
