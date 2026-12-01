"""Ground the reviewer's literal excerpts in the snapshot shown to the streamer."""

from collections.abc import Iterator
from itertools import accumulate
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.briefs import MAX_LYRICS_LENGTH, Lyrics


MAX_FINDINGS = 64


def quote_offsets(line: str, quote: str) -> Iterator[tuple[int, int]]:
    """Yield the occurrence and offset of each non-overlapping match in this line."""
    end = 0
    occurrence = 0
    while (start := line.find(quote, end)) >= 0:
        occurrence += 1
        yield occurrence, start
        end = start + len(quote)


class LyricEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    start: int = Field(ge=0, le=2 * MAX_LYRICS_LENGTH)
    end: int = Field(ge=0, le=2 * MAX_LYRICS_LENGTH)
    text: Lyrics


def retained_findings(original: str, updated: str, findings: list[dict], edits: list[LyricEdit]) -> list[dict]:
    """Replay textarea replacements. Only previously verified, untouched occurrences can survive."""
    lines = original.split("\n")
    starts = list(accumulate((len(line) + 1 for line in lines), initial=0))
    encoded = original.encode("utf-16-le")
    marks = []
    for finding in findings:
        if "start" in finding:
            offset = len(encoded[:2 * finding["start"]].decode("utf-16-le"))
            if original.startswith(finding["quote"], offset):
                marks.append((offset, finding))
            continue
        line = finding["line"] - 1
        for occurrence, offset in quote_offsets(lines[line], finding["quote"]):
            if occurrence == finding["occurrence"]:
                marks.append((starts[line] + offset, finding))
                break

    text = original
    for edit in edits:
        encoded = text.encode("utf-16-le")
        # Textarea offsets count UTF-16 code units; Python slices count Unicode code points.
        if not 0 <= edit.start <= edit.end <= len(encoded) // 2:
            return []
        try:
            start = len(encoded[:2 * edit.start].decode("utf-16-le"))
            removed = encoded[2 * edit.start:2 * edit.end].decode("utf-16-le")
        except UnicodeDecodeError:
            return []
        end = start + len(removed)
        if not removed and not edit.text:
            continue
        if len(text) - len(removed) + len(edit.text) > MAX_LYRICS_LENGTH:
            return []
        delta = len(edit.text) - len(removed)
        marks = [(offset if offset < start else offset + delta, finding) for offset, finding in marks
                 if offset + len(finding["quote"]) <= start or offset >= end]
        text = text[:start] + edit.text + text[end:]
    if text != updated:
        return []

    kept = []
    for offset, finding in marks:
        line_start = text.rfind("\n", 0, offset) + 1
        # start disambiguates overlapping repeats even when occurrence alone cannot.
        kept.append({**finding, "line": text.count("\n", 0, offset) + 1,
                     "occurrence": text.count(finding["quote"], line_start, offset) + 1,
                     "start": len(text[:offset].encode("utf-16-le")) // 2})
    return kept


def label_lines(lyrics: str) -> list[tuple[str, str]]:
    """Give each line a short reference the reviewer can copy when the wording repeats."""
    labeled = []
    for number, line in enumerate(lyrics.split("\n"), start=1):
        label = ""
        while number:
            number, digit = divmod(number - 1, 26)
            label = chr(ord("A") + digit) + label
        labeled.append((label, line))
    return labeled


class LyricFinding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    quote: str = Field(min_length=1, max_length=400)
    source: str = Field(max_length=4, pattern="^[A-Z]*$")
    before: str = Field(max_length=20000)
    after: str = Field(max_length=20000)
    scope: Literal["one", "all"]
    reason: str = Field(min_length=1, max_length=500)
    basis: Literal["twitch", "streamer"]

    def matches(self, lyrics: str, lines: list[tuple[str, str]]) -> Iterator[tuple[int, int, int]]:
        """Yield line, character offset and occurrence using the editor's non-overlapping search."""
        next_start = 0
        for line_number, (label, line) in enumerate(lines, start=1):
            line_start = next_start
            next_start += len(line) + 1
            if self.source and label != self.source:
                continue
            for occurrence, start in quote_offsets(line, self.quote):
                end = start + len(self.quote)
                if (lyrics.endswith(self.before, 0, line_start + start)
                        and lyrics.startswith(self.after, line_start + end)):
                    yield line_number, start, occurrence


class LyricReviewReply(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    findings: list[LyricFinding] = Field(max_length=MAX_FINDINGS)

    def verified_findings(self, lyrics: str, lines: list[tuple[str, str]]) -> list[dict]:
        positioned = []
        for finding in self.findings:
            if not finding.quote.strip() or not finding.reason.strip():
                raise ValueError("Empty quote or reason")
            count = 0
            for line, offset, occurrence in finding.matches(lyrics, lines):
                count += 1
                if finding.scope == "one" and count > 1:
                    raise ValueError("The quote needs more context to identify one occurrence")
                if len(positioned) == MAX_FINDINGS:
                    raise ValueError("Too many highlighted passages")
                result = {"line": line, "occurrence": occurrence, "quote": finding.quote,
                          "basis": finding.basis, "reason": finding.reason}
                positioned.append((line, offset, offset + len(finding.quote), result))
            if not count:
                raise ValueError("The quote and its context are absent from the lyrics")

        results = []
        previous_end = (0, 0)
        for line, offset, end, result in sorted(positioned, key=lambda span: span[:2]):
            if (line, offset) < previous_end:
                raise ValueError("Overlapping findings")
            results.append(result)
            previous_end = (line, end)
        return results
