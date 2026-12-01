"""Ground the reviewer's literal excerpts in the snapshot shown to the streamer."""

from collections.abc import Iterator
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


MAX_FINDINGS = 64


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
            end = 0
            occurrence = 0
            while (start := line.find(self.quote, end)) >= 0:
                occurrence += 1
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
