"""Structured findings anchored to exact occurrences in one snapshot of a song."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class LyricFinding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    line: int = Field(ge=1)
    quote: str = Field(min_length=1, max_length=400)
    occurrence: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=500)
    basis: Literal["twitch", "streamer"]

    def locate(self, lines: list[str]) -> tuple[int, int, int]:
        """Return the one-based line, character offset and occurrence in this snapshot."""
        if not self.quote.strip() or not self.reason.strip():
            raise ValueError("Empty quote or reason")
        if self.line <= len(lines):
            line = lines[self.line - 1]
            end = 0
            for _ in range(self.occurrence):
                start = line.find(self.quote, end)
                if start < 0:
                    break
                end = start + len(self.quote)
            else:
                return self.line, start, self.occurrence

        # A wrong position can only be recovered if the literal quote identifies one span.
        match = None
        for line_number, line in enumerate(lines, start=1):
            start = line.find(self.quote)
            if start < 0:
                continue
            if match is not None or line.find(self.quote, start + 1) >= 0:
                raise ValueError("Ambiguous quote at an invalid position")
            match = (line_number, start, 1)
        if match is None:
            raise ValueError("Quote is absent from the lyrics")
        return match


class LyricReviewReply(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    findings: list[LyricFinding] = Field(max_length=64)

    def verified_findings(self, lines: list[str]) -> list[dict]:
        positioned = []
        for finding in self.findings:
            line, start, occurrence = finding.locate(lines)
            anchored = {**finding.model_dump(), "line": line, "occurrence": occurrence}
            positioned.append((line, start, start + len(finding.quote), anchored))

        result = []
        previous_end = (0, 0)
        for line_number, offset, end, finding in sorted(positioned, key=lambda entry: entry[:2]):
            if (line_number, offset) < previous_end:
                raise ValueError("Overlapping findings")
            result.append(finding)
            previous_end = (line_number, end)
        return result
