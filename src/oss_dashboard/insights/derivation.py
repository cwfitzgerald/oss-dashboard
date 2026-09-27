"""The read path's trace cache.

A trace holds no clock and is a function of the stored rows, the response rule
and the permissions, so the same traces serve every render until a write lands.
Nothing here is truth: the entries live in this process only, are thrown away
when the rows change, and the toggle is still a recompute — a rule not yet
derived is derived, never read back.

The key carries the insights store's per-repository data version, so any write
retires every entry for that repository.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Sequence
from typing import NamedTuple

from .engine import PrTrace
from .models import Rule

__all__ = ["Derivations", "DerivationKey"]

#: How many derivations to hold. One repository being read under three rules,
#: with a press moving the version under it, still hits.
DEFAULT_LIMIT = 8


class DerivationKey(NamedTuple):
    """What a derivation is a function of."""

    repo: str
    rule: Rule
    version: int
    #: The excluded author logins, lowercased and sorted.
    excluded: tuple[str, ...] = ()


class Derivations:
    """Traces per key, the most recently used kept."""

    def __init__(self, limit: int = DEFAULT_LIMIT) -> None:
        self._limit = max(1, limit)
        self._entries: OrderedDict[DerivationKey, tuple[PrTrace, ...]] = OrderedDict()

    def get(self, key: DerivationKey) -> tuple[PrTrace, ...] | None:
        traces = self._entries.get(key)
        if traces is not None:
            self._entries.move_to_end(key)
        return traces

    def clear(self) -> None:
        """Throw every entry away. What an erase leaves nothing to derive from."""
        self._entries.clear()

    def put(self, key: DerivationKey, traces: Sequence[PrTrace]) -> None:
        self._entries[key] = tuple(traces)
        self._entries.move_to_end(key)
        while len(self._entries) > self._limit:
            self._entries.popitem(last=False)
