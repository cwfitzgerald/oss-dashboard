"""One pull request's wait history: its phases, and who moved inside each.

Pure. A trace, the permission cache and a `now` go in; the blocks and rows the
panel draws come out. Nothing here reads a store, and no number here is stored.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from .engine import PhaseKind, PrTrace, TraceInterval, has_write
from .models import EventKind, PrSnapshot, TimelineEvent

__all__ = [
    "GROUP_GAP",
    "HistoryAct",
    "HistoryBlock",
    "HistoryRow",
    "WaitHistory",
    "wait_history",
]

#: The silence that ends a sitting. One person's acts inside one phase are one
#: row until a whole day of silence separates them.
GROUP_GAP = timedelta(days=1)

#: What the panel calls each act. A review reads by the review state it carries.
_LABELS: dict[EventKind, str] = {
    EventKind.COMMENT: "commented",
    EventKind.THREAD_COMMENT: "commented on a line",
    EventKind.PUSH: "pushed",
    EventKind.DRAFT: "marked draft",
    EventKind.READY: "marked ready",
    EventKind.CLOSED: "closed it",
    EventKind.MERGED: "merged it",
    EventKind.REOPENED: "reopened it",
}

_REVIEW_LABELS = {
    "APPROVED": "approved",
    "CHANGES_REQUESTED": "requested changes",
}

#: The act that opens the one phase no event opened.
_FILED = "filed it"

#: Acts that read as one verb in a phrase though they are named apart in a
#: list: a line comment and a review that only carries comments are both
#: commenting, and saying so twice reads as two different things.
_VERBS = {"commented on a line": "commented", "left a review comment": "commented"}


def _label(event: TimelineEvent) -> str:
    if event.kind is EventKind.REVIEW:
        state = (event.review_state or "").strip().upper()
        return _REVIEW_LABELS.get(state, "left a review comment")
    return _LABELS.get(event.kind, event.kind.value)


def _series(words: Sequence[str]) -> str:
    if len(words) == 1:
        return words[0]
    if len(words) == 2:
        return f"{words[0]} and {words[1]}"
    return ", ".join(words[:-1]) + f", and {words[-1]}"


def _phrase(labels: Sequence[str]) -> str:
    """One person's acts as one sentence, each kind named once and counted.

    The kinds are ordered by when each of them last happened, so the phrase
    ends on what the person did last.
    """
    counts: dict[str, int] = {}
    last: dict[str, int] = {}
    for index, label in enumerate(labels):
        verb = _VERBS.get(label, label)
        counts[verb] = counts.get(verb, 0) + 1
        last[verb] = index
    ordered = sorted(counts, key=lambda verb: last[verb])
    return _series(
        [
            verb if counts[verb] == 1 else f"{verb} {counts[verb]} times"
            for verb in ordered
        ]
    )


@dataclass(frozen=True, slots=True)
class HistoryAct:
    """One act, named the way the panel names it."""

    label: str
    actor: str
    when: datetime


@dataclass(frozen=True, slots=True)
class HistoryRow:
    """One group of changes: one person, one phase, one sitting.

    `acts` runs oldest first. `write` is None where neither the permission
    cache nor the association could say.
    """

    actor: str
    write: bool | None
    author: bool
    phrase: str
    acts: tuple[HistoryAct, ...]

    @property
    def when(self) -> datetime:
        """The row's timestamp: the earliest of its acts."""
        return self.acts[0].when

    @property
    def count(self) -> int:
        return len(self.acts)


@dataclass(frozen=True, slots=True)
class HistoryBlock:
    """One phase: one unbroken stretch on one side, one draft, or one close.

    `elapsed` is None where the phase has no length to show — the closed
    stretch a pull request ends in, which the bar stops at rather than draws.
    `rows` runs oldest first.
    """

    kind: PhaseKind
    start: datetime
    end: datetime | None
    elapsed: timedelta | None
    #: Whether a merge closed it, for a `CLOSED` block. False everywhere else.
    merged: bool
    rows: tuple[HistoryRow, ...]

    @property
    def running(self) -> bool:
        """Whether this is the phase the life is still in."""
        return self.end is None and self.elapsed is not None


@dataclass(frozen=True, slots=True)
class WaitHistory:
    """The whole panel's data. `blocks` runs oldest first.

    `age` is the life the bar draws: to now while the pull request is open, and
    to the close once it is finished. The three totals add up to it, unless a
    reopen put closed time inside the life.
    """

    number: int
    blocks: tuple[HistoryBlock, ...]
    reviewer: timedelta
    author: timedelta
    draft: timedelta
    age: timedelta

    @property
    def start(self) -> datetime:
        return self.blocks[0].start

    @property
    def end(self) -> datetime | None:
        """Where the bar stops: the close, or None while the life runs on."""
        last = self.blocks[-1]
        return last.start if last.elapsed is None else last.end


def _phases(intervals: Iterable[TraceInterval]) -> list[list[TraceInterval]]:
    """Consecutive intervals of one kind, which are one phase.

    An approval restarts a reviewer clock without changing the side, so it
    splits an interval and not a phase.
    """
    phases: list[list[TraceInterval]] = []
    for interval in intervals:
        if phases and phases[-1][-1].kind is interval.kind:
            phases[-1].append(interval)
        else:
            phases.append([interval])
    return phases


def _acts(
    events: Sequence[TimelineEvent],
    pr: PrSnapshot,
    start: datetime,
    filed: bool,
) -> list[tuple[HistoryAct, TimelineEvent | None]]:
    """Every act of one phase, oldest first, the filing included.

    The first phase is opened by no event, because the filing opened it. A
    commit can carry a timestamp older than the pull request it arrived in, so
    the filing is not always the first act of that phase.
    """
    out: list[tuple[HistoryAct, TimelineEvent | None]] = []
    if filed:
        out.append((HistoryAct(_FILED, pr.author, start), None))
    out.extend(
        (HistoryAct(_label(event), event.actor, event.occurred_at), event)
        for event in events
    )
    out.sort(key=lambda pair: pair[0].when)
    return out


def _rows(
    acts: Sequence[tuple[HistoryAct, TimelineEvent | None]],
    pr: PrSnapshot,
    write: Mapping[str, bool | None],
) -> tuple[HistoryRow, ...]:
    """One phase's acts as rows: by whose hand, then by a day's silence.

    The gap has to pass `GROUP_GAP`, so a gap of exactly a day holds a sitting
    together: a day is not yet a day's silence.
    """
    hands: dict[str, list[list[HistoryAct]]] = {}
    for act, _ in acts:
        held = hands.setdefault(act.actor, [])
        if held and act.when - held[-1][-1].when <= GROUP_GAP:
            held[-1].append(act)
        else:
            held.append([act])
    author = _key(pr.author)
    rows: list[HistoryRow] = []
    for actor, sittings in hands.items():
        for sitting in sittings:
            rows.append(
                HistoryRow(
                    actor=actor or "unknown",
                    write=write.get(_key(actor)),
                    author=bool(actor) and _key(actor) == author,
                    phrase=_phrase([act.label for act in sitting]),
                    acts=tuple(sitting),
                )
            )
    rows.sort(key=lambda row: row.when)
    return tuple(rows)


def _key(login: str | None) -> str:
    return (login or "").strip().lower()


def _write_access(
    pr: PrSnapshot,
    events: Iterable[TimelineEvent],
    permissions: Mapping[str, str],
) -> dict[str, bool | None]:
    """Each person's write access, resolved once for the whole panel.

    Per person and not per row: one login carries one colour, and an act that
    says nothing about its actor — a filing, a push GitHub gave no association
    — must not read differently from the next act by the same hand.
    """
    associations: dict[str, str | None] = {_key(pr.author): pr.author_association}
    for event in events:
        held = associations.get(_key(event.actor))
        if not held:
            associations[_key(event.actor)] = event.actor_association
    return {
        login: has_write(login, association, permissions)
        for login, association in associations.items()
    }


def wait_history(
    pr: PrSnapshot,
    trace: PrTrace,
    permissions: Mapping[str, str],
    now: datetime,
) -> WaitHistory:
    """One pull request's whole life, cut into phases and rows.

    A closed stretch is a phase when a reopen ended it, because time under a
    reopened pull request is time the pull request had. The stretch a pull
    request ends closed in is not: it is over, and the bar stops at the close.
    """
    blocks: list[HistoryBlock] = []
    phases = _phases(trace.intervals)
    write = _write_access(
        pr,
        (event for interval in trace.intervals for event in interval.events),
        permissions,
    )
    for index, phase in enumerate(phases):
        events = [event for interval in phase for event in interval.events]
        start, end = phase[0].start, phase[-1].end
        last = index == len(phases) - 1
        over = last and end is None and phase[0].kind is PhaseKind.CLOSED
        blocks.append(
            HistoryBlock(
                kind=phase[0].kind,
                start=start,
                end=end,
                elapsed=None if over else (end or now) - start,
                merged=any(event.kind is EventKind.MERGED for event in events),
                rows=_rows(_acts(events, pr, start, index == 0), pr, write),
            )
        )

    def total(kind: PhaseKind) -> timedelta:
        return sum(
            (
                block.elapsed
                for block in blocks
                if block.kind is kind and block.elapsed is not None
            ),
            timedelta(),
        )

    # A finished pull request stops when it finished. Its age is the life the
    # bar draws, not the time since it was filed: a merge two years ago is not
    # a two-year-old pull request, and reading it beside totals that stop at
    # the merge would leave the difference unexplained.
    stop = blocks[-1].start if blocks[-1].elapsed is None else now
    return WaitHistory(
        number=pr.number,
        blocks=tuple(blocks),
        reviewer=total(PhaseKind.REVIEWER),
        author=total(PhaseKind.AUTHOR),
        draft=total(PhaseKind.DRAFT),
        age=stop - pr.created_at,
    )
