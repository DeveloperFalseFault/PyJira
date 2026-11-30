from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Callable


class Stopwatch:
    def __init__(
        self,
        monotonic: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._monotonic = monotonic
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._elapsed_before_start = 0.0
        self._started_at_monotonic: float | None = None
        self._work_started_at: datetime | None = None

    @property
    def running(self) -> bool:
        return self._started_at_monotonic is not None

    @property
    def elapsed_seconds(self) -> int:
        elapsed = self._elapsed_before_start
        if self._started_at_monotonic is not None:
            elapsed += self._monotonic() - self._started_at_monotonic
        return max(0, int(elapsed))

    @property
    def work_started_at(self) -> datetime | None:
        return self._work_started_at

    def start(self) -> None:
        if self.running:
            return
        self._started_at_monotonic = self._monotonic()
        if self._work_started_at is None:
            self._work_started_at = self._now()

    def pause(self) -> None:
        if self._started_at_monotonic is None:
            return
        self._elapsed_before_start += self._monotonic() - self._started_at_monotonic
        self._started_at_monotonic = None

    def reset(self) -> None:
        self._elapsed_before_start = 0.0
        self._started_at_monotonic = None
        self._work_started_at = None

    def snapshot(self) -> tuple[float, datetime | None]:
        """Capture accumulated time without changing whether the stopwatch is running."""
        elapsed = self._elapsed_before_start
        if self._started_at_monotonic is not None:
            elapsed += self._monotonic() - self._started_at_monotonic
        return max(0.0, elapsed), self._work_started_at

    def restore(self, snapshot: tuple[float, datetime | None]) -> None:
        """Restore a snapshot paused, excluding time elapsed since it was captured."""
        self._elapsed_before_start, self._work_started_at = snapshot
        self._started_at_monotonic = None


def format_duration(seconds: int) -> str:
    hours, remainder = divmod(max(seconds, 0), 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}"


def format_work_duration(seconds: int) -> str:
    hours, remainder = divmod(max(seconds, 0), 3600)
    minutes, seconds = divmod(remainder, 60)
    parts = []
    if hours:
        parts.append(f"{hours} hour{'s' if hours != 1 else ''}")
    if minutes:
        parts.append(f"{minutes} minute{'s' if minutes != 1 else ''}")
    if seconds or not parts:
        parts.append(f"{seconds} second{'s' if seconds != 1 else ''}")
    return " ".join(parts)
