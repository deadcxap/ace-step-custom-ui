"""Fit the two YuE2 voices to a new bar length on a shared ABC timing grid."""

import re
from fractions import Fraction
from math import gcd


METER = re.compile(r"^\s*M:\s*(\d+)\s*/\s*(\d+)\s*(?:%.*)?$")
UNIT = re.compile(r"^\s*L:\s*1/(\d+)\s*(?:%.*)?$")
TOKEN = re.compile(r'''\s+|"[^"|\n]*"|\[K:[^\]\n]+\]|(?P<pitch>(?:\^\^|__|[\^_=])?[A-Ga-g][,']*|z)(?P<length>\d*)(?P<tie>-?)''')
LENGTHS = (48, 32, 24, 16, 12, 8, 6, 4, 3, 2, 1)
UNSUPPORTED = "Не удалось изменить размер этой партитуры. Можно использовать исходный размер."


def _unit_field(lines, old_meter):
    indices = [i for i, line in enumerate(lines) if line.lstrip().startswith("L:")]
    if not indices:
        # ABC's implicit unit is an eighth, or a sixteenth for meters shorter than 3/4.
        return None, 8 if old_meter >= Fraction(3, 4) else 16
    if len(indices) != 1 or not (match := UNIT.fullmatch(lines[indices[0]])):
        raise ValueError(UNSUPPORTED)
    denominator = int(match[1])
    if not 1 <= denominator <= 1024 or denominator & (denominator - 1):
        raise ValueError(UNSUPPORTED)
    return indices[0], denominator


def _measures(line, start, units_per_bar):
    """Keep note spans in the original line, including their voice and layout context."""
    end = line.find("%", start)
    end = len(line) if end < 0 else end
    while start < end:
        stop = line.find("|", start, end)
        stop = end if stop < 0 else stop
        body = line[start:stop].strip()
        if body and body != "]" and not re.fullmatch(r"Z[2-4]?", body):
            notes = []
            used = 0
            while start < stop:
                token = TOKEN.match(line, start, stop)
                if token is None:
                    raise ValueError(UNSUPPORTED)
                if token["pitch"] is not None:
                    length = int(token["length"] or 1)
                    if length not in LENGTHS or token["pitch"] == "z" and token["tie"]:
                        raise ValueError(UNSUPPORTED)
                    used += length
                    notes.append((token, length))
                start = token.end()
            if used != units_per_bar:
                raise ValueError("Длительности нот и пауз в исходном такте не совпадают с размером партитуры.")
            yield notes
        start = stop + 1


def _held_note(token, length):
    # YuE2's native dialect writes longer values as tied notes or successive rests.
    if length == int(token["length"] or 1):
        return token[0]
    pitch = token["pitch"]
    if length in LENGTHS:
        return pitch + (str(length) if length != 1 else "") + token["tie"]
    parts = []
    for size in LENGTHS:
        count, length = divmod(length, size)
        parts.extend([pitch + (str(size) if size != 1 else "")] * count)
    return ("" if pitch == "z" else "-").join(parts) + token["tie"]


def change_meter(lines, music_lines, target):
    meter_line, field = next((i, m) for i, line in enumerate(lines) if (m := METER.fullmatch(line)))
    old_meter = Fraction(int(field[1]), int(field[2]))
    new_meter = Fraction(target)
    numerator, denominator = target.split("/")
    line = lines[meter_line]
    lines[meter_line] = (line[:field.start(1)] + numerator + line[field.end(1):field.start(2)]
                         + denominator + line[field.end(2):])
    unit_line, source_grid = _unit_field(lines, old_meter)
    source_units = old_meter * source_grid
    if source_units.denominator != 1:
        raise ValueError(UNSUPPORTED)
    source_units = int(source_units)
    common_step = source_units
    parts = {}
    for index, start in music_lines:
        parts[index] = list(_measures(lines[index], start, source_units))
        for measure in parts[index]:
            for _, length in measure:
                common_step = gcd(common_step, length)

    # For 3/4 <-> 6/8 only the grouping changes. Both use three quarter notes per bar.
    if old_meter == new_meter:
        return

    # Pulses shared by both voices must still coincide after rounding. Keep the
    # original note unit unless a finer grid is needed to keep every onset distinct.
    grid = source_grid
    while (new_meter * grid).denominator != 1 or new_meter * grid < source_units // common_step:
        grid *= 2
        if grid > 1024:
            raise ValueError(UNSUPPORTED)
    target_units = int(new_meter * grid)
    for index, measures in parts.items():
        line = lines[index]
        pieces = []
        cursor = 0
        for measure in measures:
            elapsed = previous = 0
            for token, length in measure:
                elapsed += length
                # Round cumulative positions, so no drift accumulates within a bar.
                boundary = (2 * elapsed * target_units + source_units) // (2 * source_units)
                pieces.extend((line[cursor:token.start()], _held_note(token, boundary - previous)))
                cursor, previous = token.end(), boundary
        lines[index] = "".join(pieces) + line[cursor:]

    if unit_line is None:
        # Changing M: can change the implicit default even if we reused the source grid.
        newline = "\r\n" if lines[meter_line].endswith("\r\n") else "\n"
        lines[meter_line] += f"L:1/{grid}{newline}"
    elif grid != source_grid:
        match = UNIT.fullmatch(lines[unit_line])
        line = lines[unit_line]
        lines[unit_line] = line[:match.start(1)] + str(grid) + line[match.end(1):]
