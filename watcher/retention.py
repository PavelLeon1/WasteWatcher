"""Balanced snapshot retention. Operates on metadata only, never on BLOBs."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
from heapq import heappop, heappush
from typing import NamedTuple

HOUR = 3600
FULL_DETAIL = 6 * HOUR
HOURLY_DETAIL = 48 * HOUR
LIFETIME = 30 * 24 * HOUR


class Record(NamedTuple):
    key: int
    target: str
    volume: str
    at: float
    size: int


def _local_time(at):
    # Resolve the system offset at this instant, not the current UTC offset.
    return datetime.fromtimestamp(at, timezone.utc).astimezone()


def prune_ids(records, now, budget, incoming=None, *, preserve_daily=False, preserve_pairs=False):
    """IDs to delete after expiry. Include the pending record before pruning.

    Order by completion timestamp, not insertion order (late writes, clock
    changes). The highest ID wins a tie. Protect the two latest measurements
    per scope even when they fall into one older calendar bucket.
    For page headroom, preserve daily anchors and pairs rather than applying
    the full compressed-byte budget policy to a nonessential reservation.
    """
    remove = []
    counts, sizes = Counter(), Counter()
    seen, days = set(), set()
    # Increasing cost of eviction. Retain the newest comparison pair last.
    extra, hourly, recent, daily, previous, latest = groups = [defaultdict(list) for _ in range(6)]
    for row in sorted(records, key=lambda r: (r.at, r.key), reverse=True):
        scope = row.target, row.volume
        age = now - row.at
        local = _local_time(row.at)
        day = scope, local.date()
        # Do not let a partial hour/day in an adjacent age band mask this one.
        # Distinguish both occurrences of an hour when clocks go back.
        bucket = day if age >= HOURLY_DETAIL else (day, local.hour, local.utcoffset(), age < FULL_DETAIL)
        duplicate = bucket in seen
        seen.add(bucket)
        if duplicate and age >= FULL_DETAIL and counts[scope] >= 2 and row.key != incoming:
            remove.append(row.key)
            continue

        counts[scope] += 1
        sizes[scope] += row.size
        if counts[scope] == 1:
            group = latest
        elif counts[scope] == 2:
            group = previous
        elif day not in days:
            group = daily
        elif age >= FULL_DETAIL:
            group = hourly
        else:
            group = extra if duplicate else recent
        days.add(day)
        if row.key != incoming:
            group[scope].append(row)

    excess = sum(sizes.values()) - budget
    eligible = groups[:3] if preserve_daily else groups[:4] if preserve_pairs else groups
    for group in eligible:
        if excess <= 0:
            break
        # Within a tier, thin the largest contributor first, oldest first
        # within a scope. Re-evaluate the share after every eviction.
        heap = []

        def queue(scope):
            oldest = group[scope][-1]
            heappush(heap, (-sizes[scope], oldest.at, oldest.key, scope))

        for scope in group:
            queue(scope)
        while excess > 0 and heap:
            *_, scope = heappop(heap)
            row = group[scope].pop()
            remove.append(row.key)
            sizes[scope] -= row.size
            excess -= row.size
            if group[scope]:
                queue(scope)
    return remove
