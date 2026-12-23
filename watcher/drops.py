"""Detect rapid losses from full-resolution space measurements."""
from collections import deque
from dataclasses import dataclass

from .scanning import MIB

DROP = 512 * MIB
WINDOW = 300 + 5  # Allow a little scheduler jitter across five minute polls.
GAP = 180


@dataclass
class Drop:
    start: float
    before: int
    detected: float
    low: int
    minimum_at: float

    @property
    def loss(self):
        return self.before - self.low


class DropWindow:
    """Track one episode at a time, including a return within five minutes."""

    def __init__(self):
        self.peaks = deque()
        self.active = None

    def observe(self, at, free):
        """Return (new episode, recovered episode). Never bridge a gap."""
        peaks = self.peaks
        if peaks and not 0 <= at - peaks[-1][0] <= GAP:
            peaks.clear()
            self.active = None
        while peaks and at - peaks[0][0] > WINDOW:
            peaks.popleft()
        while peaks and peaks[-1][1] <= free:
            peaks.pop()
        peaks.append((at, free))

        if self.active and at - self.active.detected > WINDOW:
            self.active = None
        if self.active:
            episode = self.active
            if free < episode.low:
                episode.low = free
                episode.minimum_at = at
            # A small amount of ongoing disk activity need not leave the
            # free space exactly where it was before a temporary allocation.
            if (free - episode.low) * 10 >= episode.loss * 9:
                self.active = None
                peaks.clear()
                peaks.append((at, free))
                return None, episode
        else:
            start, before = peaks[0]
            if at > start and before - free >= DROP:
                self.active = Drop(start, before, at, free, at)
                return self.active, None
        return None, None
