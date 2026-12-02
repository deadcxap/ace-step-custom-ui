"""Read and edit the two-voice ABC scores emitted by YuE2."""

import re
from dataclasses import dataclass

from app.yue_meter import METER, change_meter


TEMPO = re.compile(r"^\s*Q:\s*1\s*/\s*4\s*=\s*(\d+)\s*(?:%.*)?$")
EDITABLE_METERS = ("2/4", "3/4", "4/4", "6/8")
VOICE = re.compile(r"^(?:\[V:\s*(Vocal|Ins)\s*\]|V:\s*(Vocal|Ins)\b)\s*(.*)$", re.I)
SECTION = re.compile(r"^%\s*\[?(intro|verse|pre[- ]?chorus|chorus|bridge|interlude|outro|instrumental)\b", re.I)
INVALID = "Не удалось прочитать темп, размер или такты партитуры YuE2."


@dataclass(frozen=True)
class Block:
    start: int
    end: int
    bars: int
    intro_marker: int | None
    music_lines: tuple[tuple[int, int], ...]


def _bars(lines: list[str]) -> int:
    # Count measures once per voice. Adjacent bar lines, opening bars and trailing |] do not add one.
    notes = " ".join(lines)
    notes = re.sub(r'"[^"\n]*"|![^!\n]*!|\[[A-Za-z]:[^\]]*\]', '', notes)
    bars = 0
    for measure in notes.split('|'):
        if rest := re.fullmatch(r"\s*[:\[\]]*\s*Z(\d+)\s*[:\[\]]*\s*", measure):
            bars += int(rest[1])
        elif re.search(r"[A-Ga-gzZxX]", measure):
            bars += 1
    return bars


def _blocks(lines: list[str]) -> list[Block]:
    blocks = []
    start = None
    intro_marker = None
    voice = None
    notes = {"vocal": [], "ins": []}
    music_lines = []

    def finish(end):
        if start is None or not notes["vocal"] and not notes["ins"]:
            return
        vocal, ins = _bars(notes["vocal"]), _bars(notes["ins"])
        if not vocal or vocal != ins:
            raise ValueError(INVALID)
        blocks.append(Block(start, end, vocal, intro_marker, tuple(music_lines)))

    for i, original in enumerate(lines):
        line = original.strip()
        if section := SECTION.match(line):
            finish(i)
            start, voice = None, None
            intro_marker = i if section[1].lower() == "intro" else None
            notes = {"vocal": [], "ins": []}
            music_lines = []
            continue
        line = line.partition('%')[0].strip()
        offset = len(original) - len(original.lstrip())
        if marker := VOICE.match(line):
            # Declarations such as V:Vocal name="Voice" precede the music in some scores.
            if marker[2] and re.match(r"(?:name|s?nm|clef|transpose|octave|stem)\s*=", marker[3], re.I):
                continue
            voice = (marker[1] or marker[2]).lower()
            if voice == "vocal":
                finish(i)
                notes = {"vocal": [], "ins": []}
                music_lines = []
                start = i
            offset += marker.start(3)
            line = marker[3].strip()
        if start is not None and voice and line and not re.match(r"^[A-Za-z+]:", line):
            notes[voice].append(line)
            music_lines.append((i, offset))
    finish(len(lines))
    if not blocks:
        raise ValueError(INVALID)
    return blocks


def _read(abc: str):
    lines = abc.splitlines(keepends=True)
    meter = None
    tempo_line = None
    tempo = None
    for i, line in enumerate(lines):
        if match := TEMPO.fullmatch(line):
            if tempo_line is not None:
                raise ValueError(INVALID)
            tempo_line, tempo = i, int(match[1])
        if match := METER.fullmatch(line):
            if meter is not None:
                raise ValueError(INVALID)
            meter = int(match[1]), int(match[2])
    if not tempo or not meter or min(meter) <= 0:
        raise ValueError(INVALID)
    blocks = _blocks(lines)
    intro = []
    for block in blocks:
        if block.intro_marker is None:
            break
        intro.append(block)
    return lines, tempo_line, tempo, meter, blocks, intro


def score_info(abc: str) -> dict:
    _, _, tempo, (numerator, denominator), blocks, intro = _read(abc)
    bars = sum(block.bars for block in blocks)
    beats = numerator * 4 / denominator
    return {"tempo": tempo, "meter": f"{numerator}/{denominator}", "beats_per_bar": beats, "bars": bars,
            "duration_seconds": bars * beats * 60 / tempo, "intro_blocks": len(intro),
            "bars_per_intro_block": [block.bars for block in intro]}


def edit_score(abc: str, *, bpm: int, trim_intro_blocks: int, meter: str | None = None) -> str:
    lines, tempo_line, original_tempo, (numerator, denominator), blocks, intro = _read(abc)
    if type(bpm) is not int or (bpm != original_tempo and not 30 <= bpm <= 300):
        raise ValueError("Укажите темп партитуры от 30 до 300 BPM.")
    if (type(trim_intro_blocks) is not int or not 0 <= trim_intro_blocks <= len(intro)
            or trim_intro_blocks >= len(blocks)):
        raise ValueError("Выберите число полных блоков вступления, сохранив хотя бы один такт.")
    match = TEMPO.fullmatch(lines[tempo_line])
    line = lines[tempo_line]
    lines[tempo_line] = line[:match.start(1)] + str(bpm) + line[match.end(1):]
    if meter is not None and meter != f"{numerator}/{denominator}":
        if meter not in EDITABLE_METERS:
            raise ValueError("Выберите исходный размер партитуры или один из предложенных размеров.")
        music = (item for block in blocks[trim_intro_blocks:] for item in block.music_lines)
        change_meter(lines, music, meter)
    removed = intro[:trim_intro_blocks]
    empty_markers = {b.intro_marker for b in removed} - {b.intro_marker for b in intro[trim_intro_blocks:]}
    cuts = [(block.start, block.end) for block in removed] + [(i, i + 1) for i in empty_markers]
    for start, end in sorted(cuts, reverse=True):
        del lines[start:end]
    return "".join(lines)
