"""Sliding limits on failed logins for the panel's single HTTP worker."""

import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass


WINDOW_SECONDS = 60
SOURCE_LIMIT = 5
PANEL_LIMIT = 50


@dataclass
class _Failure:
    at: float
    source: str | None


class LoginThrottle:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._failures: deque[_Failure] = deque(maxlen=PANEL_LIMIT)

    def retry_after(self, source: str) -> int:
        now = self._clock()
        cutoff = now - WINDOW_SECONDS
        while self._failures and self._failures[0].at <= cutoff:
            self._failures.popleft()

        retry_at = now
        if len(self._failures) == PANEL_LIMIT:
            retry_at = self._failures[0].at + WINDOW_SECONDS
        source_times = [failure.at for failure in self._failures if failure.source == source]
        if len(source_times) >= SOURCE_LIMIT:
            retry_at = max(retry_at, source_times[-SOURCE_LIMIT] + WINDOW_SECONDS)
        return math.ceil(retry_at - now)

    def record_failure(self, source: str) -> None:
        self._failures.append(_Failure(self._clock(), source))

    def record_success(self, source: str) -> None:
        # A successful login resets this source but preserves the panel-wide count.
        for failure in self._failures:
            if failure.source == source:
                failure.source = None
