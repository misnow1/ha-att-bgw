"""How fast the NAT table turns over, from one read to the next. No Home Assistant imports."""

from __future__ import annotations

from collections.abc import Hashable
from dataclasses import dataclass


@dataclass
class Churn:
    opened: int  # sessions that appeared, added up over all reads
    closed: int  # sessions that disappeared
    opened_per_minute: float | None  # between the last two reads


class NatChurn:
    """Compares each read's sessions with the previous read's. A session that opens and closes
    between two reads is never seen, so the counts are a lower bound."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._keys: set[Hashable] | None = None
        self._at = 0.0
        self._opened = 0
        self._closed = 0

    def update(self, keys: set[Hashable], now: float) -> Churn:
        """`now` is a monotonic time in seconds. The first read only sets the starting point."""
        per_minute = None
        if self._keys is not None:
            opened = len(keys - self._keys)
            self._opened += opened
            self._closed += len(self._keys - keys)
            if now > self._at:
                per_minute = round(opened * 60 / (now - self._at), 1)
        self._keys, self._at = keys, now
        return Churn(self._opened, self._closed, per_minute)
