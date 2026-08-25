"""Fetch runs: the durable record of every refresh and every single-item fetch.

A run row is written once, when the fetch ends, and never touched again. There
is no `UPDATE` and no `DELETE` against `refresh_runs` anywhere in this codebase
and there must never be one. A run that failed is still a row, and so is a run
that changed nothing: the record is what proves the fetch happened.

The row holds only what the run itself did — when it ran, what each source
reported, the counts, the warnings, the rate-limit state, the error — and which
events of the log it wrote. Nothing about any item's state is stored here. What
the run did to the list is derived from the log by `logbook`, which folds each
touched item with and without the run's own events and compares.

The events are named exactly, by `seq`, and not as a span. A span cannot tell
the run's writes from anything else that landed while it ran: a done I clicked
mid-refresh, a snooze the local timer woke, or a second run overlapping this
one. `RunCollector` is what carries the exact list — the caller that registered
the run owns one and hands it to the fetch, so two runs on the same loop never
claim each other's writes.

Runs are recorded from now on. Runs from before this table existed cannot be
reconstructed, because nothing recorded them.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from .events import Event, utcnow

__all__ = [
    "RunCollector",
    "RunKind",
    "RunOutcome",
    "RunRecord",
    "RunReport",
    "RunStart",
    "SourceReport",
    "SuppliesRunReport",
    "begin_run",
    "finish_run",
]


class RunCollector:
    """The `seq` of every event one run appended.

    Handed down the fetch's call path and filled in by whatever actually writes,
    which is `Service.record_observed`. Nothing else touches it, so what it
    holds at the end is exactly the run's own work and nothing that happened
    beside it.
    """

    __slots__ = ("_seqs",)

    def __init__(self) -> None:
        self._seqs: set[int] = set()

    def add(self, events: Iterable[Event | None]) -> None:
        """Note the stored events an append returned. `None` is a duplicate."""
        for event in events:
            if event is not None and event.seq is not None:
                self._seqs.add(int(event.seq))

    @property
    def seqs(self) -> tuple[int, ...]:
        return tuple(sorted(self._seqs))


class RunKind(StrEnum):
    """What kind of fetch a run was.

    `ITEM_FETCH` is the one-item fetch behind the add field. It contacts GitHub
    for a single item, so it is a run like any other and is recorded like one.
    """

    REFRESH = "refresh"
    ITEM_FETCH = "item_fetch"


@dataclass(frozen=True, slots=True)
class SourceReport:
    """What one source did, as the run reported it."""

    name: str
    ok: bool = True
    count: int = 0
    detail: str = ""
    error: str | None = None
    incomplete: bool = False
    #: What the next press does about what this one did not read. Empty means it
    #: reads the same range again.
    next_press: str = ""

    def to_payload(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "count": self.count,
            "detail": self.detail,
            "error": self.error,
            "incomplete": self.incomplete,
            "next_press": self.next_press,
        }

    @classmethod
    def from_payload(cls, raw: Mapping[str, Any]) -> SourceReport:
        return cls(
            name=str(raw.get("name", "")),
            ok=bool(raw.get("ok", True)),
            count=int(raw.get("count", 0) or 0),
            detail=str(raw.get("detail", "") or ""),
            error=_text(raw.get("error")),
            incomplete=bool(raw.get("incomplete", False)),
            next_press=str(raw.get("next_press", "") or ""),
        )


@dataclass(frozen=True, slots=True)
class RunOutcome:
    """The run's own report on itself, as stored in the row.

    One shape covers both kinds. A single-item fetch names the item it went for
    and leaves the fan-out fields empty, which is exactly what it did.
    """

    sources: tuple[SourceReport, ...] = ()
    items_seen: int = 0
    items_recorded: int = 0
    events_recorded: int = 0
    warnings: tuple[str, ...] = ()
    item_errors: tuple[str, ...] = ()
    rate_limit: Mapping[str, Any] | None = None
    #: Set when the run could not do its job at all. Per-source and per-item
    #: failures live in `sources` and `item_errors` instead.
    error: str | None = None
    #: The item a single-item fetch went for.
    item_id: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "sources": [source.to_payload() for source in self.sources],
            "items_seen": self.items_seen,
            "items_recorded": self.items_recorded,
            "events_recorded": self.events_recorded,
            "warnings": list(self.warnings),
            "item_errors": list(self.item_errors),
            "rate_limit": dict(self.rate_limit) if self.rate_limit else None,
            "error": self.error,
            "item_id": self.item_id,
        }

    @classmethod
    def from_payload(cls, raw: Mapping[str, Any]) -> RunOutcome:
        return cls(
            sources=tuple(
                SourceReport.from_payload(entry)
                for entry in _sequence(raw.get("sources"))
                if isinstance(entry, Mapping)
            ),
            items_seen=int(raw.get("items_seen", 0) or 0),
            items_recorded=int(raw.get("items_recorded", 0) or 0),
            events_recorded=int(raw.get("events_recorded", 0) or 0),
            warnings=tuple(str(value) for value in _sequence(raw.get("warnings"))),
            item_errors=tuple(
                str(value) for value in _sequence(raw.get("item_errors"))
            ),
            rate_limit=_rate_limit(raw.get("rate_limit")),
            error=_text(raw.get("error")),
            item_id=_text(raw.get("item_id")),
        )


@dataclass(frozen=True, slots=True)
class RunReport:
    """Everything a finished fetch has to say about itself.

    `started_at` and `finished_at` are the fetch's own clock; a fetch that did
    not time itself leaves them out and the registered instants stand.
    """

    outcome: RunOutcome = field(default_factory=RunOutcome)
    viewer: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None


@runtime_checkable
class SuppliesRunReport(Protocol):
    """The whole contract between the web layer and a fetch.

    The web layer knows nothing about GitHub — the fetch is injected — so a
    result it can record is one that answers this and nothing more.
    """

    def run_report(self) -> RunReport: ...


@dataclass(frozen=True, slots=True)
class RunRecord:
    """One finished run, as stored.

    `event_seqs` is what the run wrote: the exact `seq` of every event it
    appended, and nothing that merely landed while it ran. It is empty for a run
    that wrote nothing, and `None` only for a row recorded before runs named
    their events — those cannot be reconstructed, so the span below stands in.

    `seq_from` is exclusive and `seq_to` inclusive, and both are read off the log
    itself, before and after. They are kept for display and for those older rows;
    what belongs to the run is `event_seqs`.
    """

    run_id: str
    kind: RunKind
    started_at: datetime
    finished_at: datetime
    seq_from: int
    seq_to: int
    viewer: str | None = None
    outcome: RunOutcome = field(default_factory=RunOutcome)
    event_seqs: tuple[int, ...] | None = None

    @property
    def ok(self) -> bool:
        return self.outcome.error is None

    @property
    def duration(self) -> float:
        return (self.finished_at - self.started_at).total_seconds()

    @property
    def wrote_events(self) -> bool:
        if self.event_seqs is None:
            return self.seq_to > self.seq_from
        return bool(self.event_seqs)


@dataclass(frozen=True, slots=True)
class RunStart:
    """A run that has been registered but has not finished yet.

    Nothing is stored until it does. Holding the start rather than writing a row
    up front is what keeps the table append-only: there is no half-written row
    to come back and update.

    `collector` is the run's own, and is what the fetch fills in.
    """

    kind: RunKind
    started_at: datetime
    seq_from: int
    collector: RunCollector = field(default_factory=RunCollector)


def begin_run(store, kind: RunKind) -> RunStart:
    """Note where the log stands before a fetch starts, and open a collector."""
    return RunStart(
        kind=RunKind(kind), started_at=utcnow(), seq_from=store.max_event_seq()
    )


def finish_run(
    store,
    start: RunStart,
    *,
    viewer: str | None = None,
    outcome: RunOutcome | None = None,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
) -> RunRecord:
    """Write the one row for a finished run, whatever it did.

    `started_at` and `finished_at` override the registered instants, so a fetch
    that timed itself is reported by its own clock. What the run wrote is the
    collector's, so a fetch that died part way still records the events it had
    already appended.
    """
    record = RunRecord(
        run_id=uuid.uuid4().hex,
        kind=start.kind,
        started_at=started_at or start.started_at,
        finished_at=finished_at or utcnow(),
        seq_from=start.seq_from,
        seq_to=store.max_event_seq(),
        viewer=viewer,
        outcome=outcome or RunOutcome(),
        event_seqs=start.collector.seqs,
    )
    store.record_run(record)
    return record


def _text(raw: object) -> str | None:
    if raw is None:
        return None
    text = str(raw)
    return text or None


def _sequence(raw: object) -> Sequence[Any]:
    if isinstance(raw, str) or not isinstance(raw, Sequence):
        return ()
    return raw


def _rate_limit(raw: object) -> dict[str, Any] | None:
    """A stored reading. Counts read back as numbers, instants as the text they
    were written as; anything else is dropped."""
    if not isinstance(raw, Mapping):
        return None
    out: dict[str, Any] = {}
    for key, value in raw.items():
        try:
            out[str(key)] = int(value)
        except (TypeError, ValueError):
            if isinstance(value, str):
                out[str(key)] = value
    return out or None
