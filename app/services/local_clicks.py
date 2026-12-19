"""In-process click buffer used when Redis is unavailable.

Instead of one `UPDATE ... SET clicks = clicks + 1` per redirect (which piles
row-lock contention onto viral links exactly when Redis is down), clicks are
counted in memory and written by the same periodic flush. The trade-off: a
crash loses at most one flush interval of this process's clicks.
"""
from collections import Counter

_pending: Counter[str] = Counter()


def add(short_code: str, count: int = 1) -> None:
    _pending[short_code] += count


def pending(short_code: str) -> int:
    return _pending.get(short_code, 0)


def drain() -> dict[str, int]:
    deltas = dict(_pending)
    _pending.clear()
    return deltas


def restore(deltas: dict[str, int]) -> None:
    _pending.update(deltas)


def discard(short_code: str) -> None:
    _pending.pop(short_code, None)
