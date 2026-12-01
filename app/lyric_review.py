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


class LyricReviewReply(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    findings: list[LyricFinding] = Field(max_length=64)

    def verified_findings(self, lines: list[str]) -> list[dict]:
        positioned = []
        for finding in self.findings:
            if finding.line > len(lines) or not finding.quote.strip() or not finding.reason.strip():
                raise ValueError("Missing line, quote or reason")
            line = lines[finding.line - 1]
            end = 0
            for _ in range(finding.occurrence):
                start = line.find(finding.quote, end)
                if start < 0:
                    raise ValueError("Quote does not occur at the stated location")
                end = start + len(finding.quote)
            positioned.append((finding.line, start, end, finding))

        result = []
        previous_end = (0, 0)
        for line_number, offset, end, finding in sorted(positioned, key=lambda entry: entry[:2]):
            if (line_number, offset) < previous_end:
                raise ValueError("Overlapping findings")
            result.append(finding.model_dump())
            previous_end = (line_number, end)
        return result
