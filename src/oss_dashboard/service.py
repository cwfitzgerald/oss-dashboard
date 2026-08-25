"""Orchestration over the store and the evaluator.

Thin by design: it appends events, projects them, and publishes what changed.
Every rule lives in `evaluate`; every write lives in `store`.

Nothing here contacts GitHub. `record_observed` is where the GitHub layer hands
over what a refresh saw, and it is the only way observed activity enters the log.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from enum import StrEnum
from typing import NamedTuple

from .bus import Bus, Message
from .config import (
    DEFAULT_DASHBOARD_TIERS,
    DEFAULT_INSIGHTS_TIERS,
    DEFAULT_PRIORITY_SCHEME,
    Config,
    ConfigError,
    PriorityScheme,
    WaitTier,
)
from .evaluate import (
    Projection,
    ReminderInfo,
    SnoozeInfo,
    evaluate,
    reminder_in_force,
    snooze_in_force,
)
from .events import (
    AttentionReason,
    Event,
    EventKind,
    ItemIdentity,
    ItemState,
    ItemType,
    RepoKind,
    repo_kind_change_natural_key,
    tool_event,
    utcnow,
)
from .routing import GitHubRef
from .runs import RunCollector
from .snooze import DEFAULT_SNOOZE_PRESETS, SnoozePreset, resolve_preset
from .store import Store

__all__ = [
    "EXTERNAL_REPOSITORY_BUCKET",
    "REPO_KINDS_KEY",
    "TODO_REPOSITORY_BUCKET",
    "TODO_REPOSITORY_LABEL",
    "TOPIC_ITEM",
    "TOPIC_REFRESH",
    "TOPIC_STALE",
    "Filters",
    "GroupKey",
    "ItemGroup",
    "ReminderFilter",
    "Service",
    "SnoozeFilter",
    "SortKey",
    "Wake",
    "WakeKind",
]

#: Bus topics published by this module. Refresh progress uses TOPIC_REFRESH and
#: is published by the GitHub layer, not here.
TOPIC_ITEM = "item"
TOPIC_REFRESH = "refresh"

#: Every connected page has to start over: what it holds cannot be patched into
#: what is now true. Published by the erasures and by nothing else. Item updates
#: say "re-render this row"; this says "you know nothing".
TOPIC_STALE = "stale"

#: Repository filter value for items in repos that are not configured.
EXTERNAL_REPOSITORY_BUCKET = "external"

#: Repository filter value for plain TODOs, which have no repository at all.
#: Neither bucket can collide with a configured repository, which is owner/name.
TODO_REPOSITORY_BUCKET = "todo"

#: What that bucket is called on screen, where every other group is a repository.
TODO_REPOSITORY_LABEL = "TODO"

#: Where the configured kind of each repository was last seen, so a change made
#: while nothing was running is noticed on the next boot. Beside the log, not in
#: it: the log holds what happened to items, this holds what the tool last read.
REPO_KINDS_KEY = "config:repo_kinds"


class SnoozeFilter(StrEnum):
    """Snooze axis. Any value here implies done and overrides the State axis."""

    PENDING = "pending"  # has a pending wake
    PLAIN_DONE = "plain_done"  # done with no pending wake


class ReminderFilter(StrEnum):
    """Reminder axis. A plain AND: it implies nothing about any other axis.

    A reminder can be pending on an active item or on a done one, and a done
    item with a pending reminder and no pending wake is plain done.
    """

    PENDING = "pending"  # has a pending reminder
    NONE = "none"  # no pending reminder


class SortKey(StrEnum):
    PRIORITY = "priority"
    REPOSITORY = "repository"
    WAITING = "waiting"
    ARCHIVED = "archived"


class GroupKey(StrEnum):
    PRIORITY = "priority"
    REPOSITORY = "repository"


@dataclass(frozen=True, slots=True)
class Filters:
    """One filter selection. Axes combine with AND, values within an axis with OR.

    An empty set on an axis means "no constraint on this axis".
    """

    states: frozenset[ItemState] = frozenset({ItemState.ACTIVE})
    snooze: frozenset[SnoozeFilter] = frozenset()
    waking_before: datetime | None = None
    reminders: frozenset[ReminderFilter] = frozenset()
    #: Level identifiers. An item on a level I have removed filters as the
    #: default, so matching compares resolved levels rather than raw values.
    priorities: frozenset[str] = frozenset()
    repositories: frozenset[str] = frozenset()
    repo_kinds: frozenset[RepoKind] = frozenset()
    item_types: frozenset[ItemType] = frozenset()
    reasons: frozenset[AttentionReason] = frozenset()
    waiting_longer_than: timedelta | None = None
    title_contains: str | None = None
    unread: bool = False

    @property
    def snooze_axis_active(self) -> bool:
        return bool(self.snooze) or self.waking_before is not None


@dataclass(frozen=True, slots=True)
class ItemGroup:
    label: str
    key: str
    items: tuple[Projection, ...]


class WakeKind(StrEnum):
    SNOOZE = "snooze"
    REMINDER = "reminder"


@dataclass(frozen=True, slots=True)
class Wake:
    """One local timer that came due and was processed."""

    item_id: str
    wake_at: datetime
    projection: Projection
    kind: WakeKind = WakeKind.SNOOZE


class Service:
    def __init__(
        self,
        store: Store,
        config: Config,
        bus: Bus | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._store = store
        self._config = config
        self._bus = bus
        self._clock = clock

    @property
    def store(self) -> Store:
        return self._store

    @property
    def config(self) -> Config:
        return self._config

    @property
    def bus(self) -> Bus | None:
        return self._bus

    def now(self) -> datetime:
        return self._clock()

    @property
    def priorities(self) -> PriorityScheme:
        """The configured levels, for resolving what a projection's identifier means.

        A configuration too broken to read still has to sort and group a list,
        so this falls back to the shipped levels rather than failing the page.
        """
        try:
            return self._config.priority_scheme
        except ConfigError:
            return DEFAULT_PRIORITY_SCHEME

    @property
    def snooze_presets(self) -> tuple[SnoozePreset, ...]:
        """The configured time presets, or the shipped ones when the file cannot be read.

        A time menu still has to open on a configuration too broken to read.
        """
        try:
            return self._config.snooze_presets
        except ConfigError:
            return DEFAULT_SNOOZE_PRESETS

    @property
    def wait_tiers(self) -> tuple[WaitTier, ...]:
        """The dashboard clock's tiers, or the shipped ones when the file cannot be read."""
        try:
            return self._config.wait_tiers
        except ConfigError:
            return DEFAULT_DASHBOARD_TIERS

    @property
    def insights_wait_tiers(self) -> tuple[WaitTier, ...]:
        """The insights clock's tiers, or the shipped ones when the file cannot be read."""
        try:
            return self._config.insights_wait_tiers
        except ConfigError:
            return DEFAULT_INSIGHTS_TIERS

    def reload_config(self, config: Config) -> None:
        """Swap in a re-read configuration. Projections re-derive on next read.

        Repository kinds are reconciled here, so a kind changed on the settings
        screen is recorded against the items in that repo at the moment it
        changes rather than waiting for the next boot.
        """
        self._config = config
        self.reconcile_repo_kinds()

    # -- reading --------------------------------------------------------------

    def projection(self, item_id: str, now: datetime | None = None) -> Projection | None:
        identity = self._store.get_item(item_id)
        if identity is None:
            return None
        return evaluate(
            identity, self._store.events_for(item_id), self._config, now or self.now()
        )

    def projections(self, now: datetime | None = None) -> list[Projection]:
        """Project every tracked item. One pass over the log."""
        moment = now or self.now()
        grouped = self._store.events_by_item()
        out: list[Projection] = []
        for identity in self._store.list_items():
            out.append(
                evaluate(
                    identity, grouped.get(identity.item_id, []), self._config, moment
                )
            )
        return out

    def history(self, item_id: str) -> list[Event]:
        """The item's event log, oldest first. The history modal is a view of this."""
        return self._store.events_for(item_id)

    # -- in-tool actions ------------------------------------------------------

    def add_manual_item(self, text: str, now: datetime | None = None) -> Projection:
        """Add a plain TODO, stored verbatim."""
        moment = now or self.now()
        identity = self._store.ensure_item(ItemIdentity.for_todo())
        self._store.append(
            tool_event(identity, EventKind.ITEM_ADDED, moment, payload={"text": text})
        )
        return self._publish(identity.item_id, moment)

    def add_github_item(
        self,
        ref: GitHubRef,
        now: datetime | None = None,
        title: str | None = None,
    ) -> Projection:
        """Track a GitHub item I named by hand.

        Adds nothing but the in-tool event: this never contacts GitHub. The
        item's title, type, author and activity arrive as observed events,
        whether from the single-item fetch the caller may run next or from a
        later refresh. The add stands either way.
        """
        moment = now or self.now()
        identity = self._store.ensure_item(
            ItemIdentity.for_github(ref.owner, ref.name, ref.number, ref.item_type)
        )
        payload: dict[str, object] = {"reference": str(ref)}
        if title is not None:
            payload["title"] = title
        if ref.item_type is not None:
            # In the log, not only in the identity row: the type has to be
            # derivable from the log like everything else. It is a guess until
            # GitHub says otherwise, so the fold reads it last.
            payload["item_type"] = ref.item_type.value
        self._store.append(
            tool_event(identity, EventKind.ITEM_ADDED, moment, payload=payload)
        )
        return self._publish(identity.item_id, moment)

    def mark_done(self, item_id: str, now: datetime | None = None) -> Projection:
        moment = now or self.now()
        identity = self._require(item_id)
        self._store.append(tool_event(identity, EventKind.MARKED_DONE, moment))
        return self._publish(item_id, moment)

    def snooze(
        self, item_id: str, wake_at: datetime, now: datetime | None = None
    ) -> Projection:
        """Snooze until an absolute instant.

        The instant is stored as given; it is never re-resolved. This marks the
        item done without advancing the dismissal watermark, so it returns
        carrying its original attention reasons.

        A wake time that has already passed is refused. Such a snooze is due the
        moment it is written and never stops being due, so the timer would wake
        it again on every pass and the log would grow without bound.
        """
        moment = now or self.now()
        _require_future(wake_at, moment, "wake time")
        identity = self._require(item_id)
        current = self.projection(item_id, moment)
        priority = (
            current.priority if current is not None else self.priorities.default_id
        )
        self._store.append(
            tool_event(
                identity,
                EventKind.SNOOZED,
                moment,
                payload={
                    "wake_at": wake_at.isoformat(),
                    "priority": priority,
                },
            )
        )
        return self._publish(item_id, moment)

    def snooze_with_preset(
        self,
        item_id: str,
        preset: SnoozePreset,
        now: datetime | None = None,
        default_wake_time: time | None = None,
    ) -> Projection:
        """Resolve a preset against the clock and snooze to the resulting instant."""
        moment = now or self.now()
        wake_at = resolve_preset(
            preset,
            moment,
            default_wake_time=default_wake_time or self._config.default_wake_time,
        )
        return self.snooze(item_id, wake_at, now=moment)

    def set_reminder(
        self,
        item_id: str,
        wake_at: datetime,
        *,
        also_snooze: bool = False,
        now: datetime | None = None,
    ) -> Projection:
        """Schedule the item to become active at an absolute instant.

        Where a snooze suppresses, this guarantees a return: it fires whatever
        the item's state, marking it done does not call it off, and only
        cancelling it or setting another ends it early. It suppresses nothing,
        so activity can still bring the item back sooner, and it fires through a
        standing snooze, ending the suppression that snooze had left.

        `also_snooze` applies both — quiet until the instant, a guaranteed
        return at it — by writing the snooze alongside the reminder.

        A time that has already passed is refused, for the same reason a snooze
        into the past is: it would be due the moment it is written.
        """
        moment = now or self.now()
        _require_future(wake_at, moment, "reminder time")
        identity = self._require(item_id)
        if also_snooze:
            current = self.projection(item_id, moment)
            priority = (
                current.priority if current is not None else self.priorities.default_id
            )
            self._store.append(
                tool_event(
                    identity,
                    EventKind.SNOOZED,
                    moment,
                    payload={
                        "wake_at": wake_at.isoformat(),
                        "priority": priority,
                    },
                )
            )
        self._store.append(
            tool_event(
                identity,
                EventKind.REMINDER_SET,
                moment,
                payload={
                    "wake_at": wake_at.isoformat(),
                    "also_snooze": bool(also_snooze),
                },
            )
        )
        return self._publish(item_id, moment)

    def set_reminder_with_preset(
        self,
        item_id: str,
        preset: SnoozePreset,
        *,
        also_snooze: bool = False,
        now: datetime | None = None,
        default_wake_time: time | None = None,
    ) -> Projection:
        """Resolve a preset against the clock and remind at the resulting instant.

        Both menus draw on the same time presets, so this resolves them the way
        a snooze does: once, now, to a stored instant that is never re-resolved.
        """
        moment = now or self.now()
        wake_at = resolve_preset(
            preset,
            moment,
            default_wake_time=default_wake_time or self._config.default_wake_time,
        )
        return self.set_reminder(
            item_id, wake_at, also_snooze=also_snooze, now=moment
        )

    def cancel_reminder(self, item_id: str, now: datetime | None = None) -> Projection:
        """Call off a pending reminder.

        Only the reminder: a snooze written alongside it keeps its own
        suppression, which is the thing I asked for separately. With nothing
        pending this writes nothing.
        """
        moment = now or self.now()
        identity = self._require(item_id)
        if reminder_in_force(self._store.events_for(item_id)) is not None:
            self._store.append(tool_event(identity, EventKind.REMINDER_CANCELLED, moment))
        return self._publish(item_id, moment)

    def set_priority(
        self, item_id: str, priority: str, now: datetime | None = None
    ) -> Projection:
        """Move an item to a level, by identifier.

        The identifier is what the log stores, so a level renamed later is
        renamed on this event too, and one removed later still reads back.

        On a done item this makes it active again first: a priority change is
        a triage act, and triage belongs on the list.
        """
        moment = now or self.now()
        identity = self._require(item_id)
        current = self.projection(item_id, moment)
        if current is not None and current.state is not ItemState.ACTIVE:
            self._store.append(tool_event(identity, EventKind.MADE_ACTIVE, moment))
        self._store.append(
            tool_event(
                identity,
                EventKind.PRIORITY_CHANGED,
                moment,
                payload={"priority": str(priority)},
            )
        )
        return self._publish(item_id, moment)

    def mark_read(self, item_id: str, now: datetime | None = None) -> Projection:
        """Record that I read the item. Answers nothing and moves no watermark."""
        moment = now or self.now()
        identity = self._require(item_id)
        self._store.append(tool_event(identity, EventKind.MARKED_READ, moment))
        return self._publish(item_id, moment)

    def keep_unread(self, item_id: str, now: datetime | None = None) -> Projection:
        """Stand the item unread again, taking back the read before it."""
        moment = now or self.now()
        identity = self._require(item_id)
        self._store.append(tool_event(identity, EventKind.KEPT_UNREAD, moment))
        return self._publish(item_id, moment)

    def make_active(self, item_id: str, now: datetime | None = None) -> Projection:
        """Put a done item back on the list, keeping the priority it had.

        This rescinds the done before it, so the item returns as it was: its
        surviving reasons, its clock, and its priority.
        """
        moment = now or self.now()
        identity = self._require(item_id)
        self._store.append(tool_event(identity, EventKind.MADE_ACTIVE, moment))
        return self._publish(item_id, moment)

    # -- repository kinds -----------------------------------------------------

    def record_repo_kind_change(
        self,
        owner: str,
        name: str,
        kind: RepoKind | str,
        now: datetime | None = None,
    ) -> list[Projection]:
        """Record a repository's new kind against every item tracked in it.

        Contacts nothing. A repo becoming exclusive arms the sweep on the open
        items already tracked: the event is later in the log than any watermark
        written while the repo was still shared, so it reaches items the tool
        had settled, and the waiting clock still runs from each item's creation.
        Becoming anything else retires the pill and leaves the item where it is.

        Written per item and only where it is a change: an item whose log already
        says this kind has nothing to record, so the walk is repeatable.
        """
        moment = now or self.now()
        resolved = RepoKind(kind)
        out: list[Projection] = []
        for identity in self._store.items_in_repo(owner, name):
            if self._write_kind(identity, resolved, moment) is None:
                continue
            out.append(self._publish(identity.item_id, moment))
        return out

    def _write_kind(
        self, identity: ItemIdentity, kind: RepoKind, moment: datetime
    ) -> Event | None:
        """Append one item's kind change, or nothing when the log already says it."""
        if self._last_recorded_kind(identity.item_id) is kind:
            return None
        return self._store.append(
            tool_event(
                identity,
                EventKind.REPO_KIND_CHANGED,
                moment,
                payload={"kind": kind.value, "repository": identity.full_name},
                natural_key=repo_kind_change_natural_key(
                    identity.item_id, kind, moment
                ),
            )
        )

    def _last_recorded_kind(self, item_id: str) -> RepoKind | None:
        """The kind this item's log last recorded, or None if it records none."""
        found: RepoKind | None = None
        for event in self._store.events_for(item_id):
            if event.kind is not EventKind.REPO_KIND_CHANGED:
                continue
            try:
                found = RepoKind(str(event.payload.get("kind", "")))
            except ValueError:
                continue
        return found

    def reconcile_repo_kinds(self, now: datetime | None = None) -> list[Projection]:
        """Catch up on repository kinds that moved while nothing was running.

        Reads the configuration and the log and contacts nothing, so it is safe
        on startup. The first run over a database written before kinds were
        recorded is the repair: every configured exclusive repo records its
        kind, which recovers the items settled back when it was not exclusive.
        """
        moment = now or self.now()
        recorded = self._recorded_repo_kinds()
        current = {
            repo.full_name.lower(): repo.kind.value
            for repo in self._config.repositories
        }
        changed: list[Projection] = []
        for full_name, kind in current.items():
            was = recorded.get(full_name)
            if was == kind:
                continue
            if was is None and kind != RepoKind.EXCLUSIVE.value:
                # Nothing to repair: a repo that has only ever been shared armed
                # no sweep, so there is no pill to retire and none to arm.
                continue
            changed.extend(self._record_kind_of(full_name, RepoKind(kind), moment))
        # A repository leaving the configuration writes nothing. Removing it
        # removes a setting and nothing else: it reads external from here on, so
        # no sweep arms afresh, but the sweeps it already covers stand until each
        # item is marked done or closes or merges.
        self._store.set_fetch_state(REPO_KINDS_KEY, json.dumps(current, sort_keys=True))
        return changed

    def _record_kind_of(
        self, full_name: str, kind: RepoKind, moment: datetime
    ) -> list[Projection]:
        owner, _, name = full_name.partition("/")
        return self.record_repo_kind_change(owner, name, kind, now=moment)

    def _recorded_repo_kinds(self) -> dict[str, str]:
        raw = self._store.get_fetch_state(REPO_KINDS_KEY)
        if not raw:
            return {}
        try:
            loaded = json.loads(raw)
        except ValueError:
            return {}
        if not isinstance(loaded, dict):
            return {}
        return {str(key): str(value) for key, value in loaded.items()}

    # -- observed GitHub activity ---------------------------------------------

    def record_observed(
        self,
        identity: ItemIdentity,
        events: Sequence[Event],
        now: datetime | None = None,
        collector: RunCollector | None = None,
    ) -> Projection:
        """Record what a refresh saw for one item.

        Duplicate natural keys are dropped, so calling this again with the same
        observations changes nothing.

        `collector` belongs to the run this observation is part of, and is given
        the events that were actually appended. It is the only thing that knows
        which writes were the run's own, so a second run overlapping this one,
        an action I took while it ran, and a timer that fired underneath it are
        all left out by construction.

        Whether the item was done before the batch is what decides the synthetic
        watermark. A done item returns only for a trigger nothing answered, so
        one that ends the batch on the list with nothing outstanding never really
        returned: it is written done at `now`, which is also how an item seen for
        the first time and needing nothing arrives done. An item that was already
        on the list keeps its place — observed activity settles its reasons and
        its clock but never takes it off.

        The batch and that watermark land in one transaction. Half of it is worse
        than none: the events alone can leave the item on the list with nothing
        outstanding, and the next refresh would read it as one that was already
        active and never file it.
        """
        moment = now or self.now()
        stored_identity = self._store.ensure_item(identity)
        if (
            identity.item_type is not None
            and stored_identity.item_type is not identity.item_type
        ):
            # The stored type may be what an `/issues/N` URL claimed. GitHub has
            # now said what the item is, and that outranks the claim.
            stored_identity = (
                self._store.update_item_type(identity.item_id, identity.item_type)
                or stored_identity
            )
        with self._store.transaction():
            was_done = self._was_done(stored_identity, moment)
            stored = self._store.append_many(events)
            if collector is not None:
                collector.add(stored)
            exclusivity = self._record_exclusivity(stored_identity, moment)
            if collector is not None:
                collector.add([exclusivity])
            projection = self._project(stored_identity, moment)
            if was_done and _needs_synthetic_watermark(projection):
                watermark = self._store.append(
                    tool_event(stored_identity, EventKind.SYNTHETIC_DONE, moment)
                )
                if collector is not None:
                    collector.add([watermark])
                projection = self._project(stored_identity, moment)
        self._publish_projection(projection)
        return projection

    def _record_exclusivity(
        self, identity: ItemIdentity, moment: datetime
    ) -> Event | None:
        """Record the repository's kind against an item the first time it is seen.

        The sweep is a standing reason, so it has to outlive the repository
        leaving the configuration — and a removal writes nothing, by design. This
        is what puts the exclusivity in the log, where every reason has to come
        from: the same record an already-tracked item gets when its repo becomes
        exclusive, written at the moment this one is tracked instead.

        Only exclusive repositories, because only exclusivity raises a reason,
        and only where the log does not already say so, which is what makes a
        repeated refresh write nothing.
        """
        if identity.owner is None or identity.repo is None:
            return None
        if (
            self._config.repo_kind_for(identity.owner, identity.repo)
            is not RepoKind.EXCLUSIVE
        ):
            return None
        return self._write_kind(identity, RepoKind.EXCLUSIVE, moment)

    def _project(self, identity: ItemIdentity, moment: datetime) -> Projection:
        return evaluate(
            identity,
            self._store.events_for(identity.item_id),
            self._config,
            moment,
        )

    def _was_done(self, identity: ItemIdentity, moment: datetime) -> bool:
        """Whether the item was off the list before this batch.

        An item with no events at all is done: it has never been evaluated, so
        nothing has ever put it on the list.
        """
        before = self._project(identity, moment)
        return before.state is ItemState.DONE and before.snooze is None

    # -- local timers ---------------------------------------------------------

    def _open_timers(self, moment: datetime) -> _Timers:
        """Every pending timer, in one pass over the log.

        The whole log is read to answer this, so it is read once: what is due
        now, and the earliest instant still ahead. `evaluate` reads the same
        scans, so the timer and the projection cannot disagree about which
        snooze or reminder is the live one.
        """
        snoozes: list[tuple[str, SnoozeInfo]] = []
        reminders: list[tuple[str, ReminderInfo]] = []
        ahead: list[datetime] = []
        for item_id, events in self._store.events_by_item().items():
            snooze = snooze_in_force(events)
            if snooze is not None:
                if snooze.wake_at <= moment:
                    snoozes.append((item_id, snooze))
                else:
                    ahead.append(snooze.wake_at)
            reminder = reminder_in_force(events)
            if reminder is not None:
                if reminder.wake_at <= moment:
                    reminders.append((item_id, reminder))
                else:
                    ahead.append(reminder.wake_at)
        return _Timers(snoozes, reminders, min(ahead) if ahead else None)

    def due_snoozes(self, now: datetime | None = None) -> list[tuple[str, SnoozeInfo]]:
        """Snoozes whose wake time has passed and that have not been woken yet."""
        return self._open_timers(now or self.now()).snoozes

    def due_reminders(
        self, now: datetime | None = None
    ) -> list[tuple[str, ReminderInfo]]:
        """Reminders whose time has passed and that have not fired yet."""
        return self._open_timers(now or self.now()).reminders

    def next_wake_at(self, now: datetime | None = None) -> datetime | None:
        """The earliest future snooze wake or reminder, for whoever owns the timer.

        This module does not run a timer. Nothing here is on a schedule.
        """
        return self._open_timers(now or self.now()).next_at

    def process_due_wakes(self, now: datetime | None = None) -> list[Wake]:
        """Fire every local timer whose instant has passed and report what changed.

        Local only: neither a snooze wake nor a reminder needs an API call.
        Repeating this is a no-op because both are recorded in the log.

        Snoozes go first, so an item holding both — what the remind-me "also
        snooze" switch writes — returns from its snooze before the reminder
        looks at it, exactly as the projection folds the two.
        """
        moment = now or self.now()
        return self._fire(self._open_timers(moment), moment)

    def run_timers(
        self, now: datetime | None = None
    ) -> tuple[list[Wake], datetime | None]:
        """Fire what is due and say when to come back. What the web timer calls.

        One pass over the log when nothing is due, which is the usual case. A
        fire needs a second: a reminder firing ends the snooze it fired through,
        so the next instant has to be read after the writes, not before them.
        """
        moment = now or self.now()
        timers = self._open_timers(moment)
        woken = self._fire(timers, moment)
        if not woken:
            return woken, timers.next_at
        return woken, self._open_timers(moment).next_at

    def _fire(self, timers: _Timers, moment: datetime) -> list[Wake]:
        due: list[tuple[WakeKind, str, datetime]] = [
            (WakeKind.SNOOZE, item_id, info.wake_at)
            for item_id, info in timers.snoozes
        ]
        due += [
            (WakeKind.REMINDER, item_id, info.wake_at)
            for item_id, info in timers.reminders
        ]
        woken: list[Wake] = []
        for kind, item_id, wake_at in due:
            identity = self._require(item_id)
            self._store.append(
                tool_event(
                    identity,
                    _WAKE_EVENT_KINDS[kind],
                    wake_at,
                    payload={"wake_at": wake_at.isoformat()},
                )
            )
            woken.append(
                Wake(
                    item_id=item_id,
                    wake_at=wake_at,
                    projection=self._publish(item_id, moment),
                    kind=kind,
                )
            )
        return woken

    # -- filtering, sorting, grouping -----------------------------------------

    def matches(
        self, projection: Projection, filters: Filters, now: datetime | None = None
    ) -> bool:
        return _matches(projection, filters, now or self.now(), self.priorities)

    def filter_items(
        self,
        projections: Iterable[Projection],
        filters: Filters,
        now: datetime | None = None,
    ) -> list[Projection]:
        moment = now or self.now()
        scheme = self.priorities
        return [p for p in projections if _matches(p, filters, moment, scheme)]

    def sort_items(
        self,
        projections: Iterable[Projection],
        key: SortKey = SortKey.WAITING,
        *,
        descending: bool = False,
    ) -> list[Projection]:
        """Sort for display.

        Triage sorts highest, longest-waiting sorts first, and `ARCHIVED` sorts
        most-recently-acted-on first — the archive default. `descending` reverses
        whichever order the key produces.
        """
        items = list(projections)
        scheme = self.priorities
        match key:
            case SortKey.PRIORITY:
                items.sort(key=lambda p: (scheme.rank(p.priority), _waiting_key(p)))
            case SortKey.REPOSITORY:
                items.sort(key=lambda p: (_repository_key(p), _waiting_key(p)))
            case SortKey.WAITING:
                items.sort(key=_waiting_key)
            case SortKey.ARCHIVED:
                items.sort(key=_archive_key, reverse=True)
        if descending:
            items.reverse()
        return items

    def group_items(
        self,
        projections: Iterable[Projection],
        key: GroupKey = GroupKey.PRIORITY,
    ) -> list[ItemGroup]:
        items = list(projections)
        scheme = self.priorities
        groups: dict[str, list[Projection]] = {}
        labels: dict[str, str] = {}
        for projection in items:
            match key:
                case GroupKey.PRIORITY:
                    # Resolved, so items on a level I removed group under the
                    # default alongside everything else that lands there.
                    level = scheme.level(projection.priority)
                    group_key = level.id
                    label = level.name
                case GroupKey.REPOSITORY:
                    # An external one-off has a repository and groups under it.
                    # Only a plain TODO has none, and it has a bucket of its own.
                    group_key = (
                        projection.identity.full_name or TODO_REPOSITORY_BUCKET
                    )
                    label = (
                        group_key
                        if projection.identity.full_name
                        else TODO_REPOSITORY_LABEL
                    )
                case _:  # pragma: no cover - GroupKey is closed
                    raise ValueError(f"unknown group key {key!r}")
            groups.setdefault(group_key, []).append(projection)
            labels[group_key] = label

        if key is GroupKey.PRIORITY:
            order = sorted(groups, key=scheme.rank)
        else:
            order = sorted(groups)
        return [
            ItemGroup(label=labels[k], key=k, items=tuple(groups[k])) for k in order
        ]

    # -- internals ------------------------------------------------------------

    def _require(self, item_id: str) -> ItemIdentity:
        identity = self._store.get_item(item_id)
        if identity is None:
            raise KeyError(f"no such item: {item_id}")
        return identity

    def _publish(self, item_id: str, now: datetime) -> Projection:
        projection = self.projection(item_id, now)
        if projection is None:  # pragma: no cover - item guaranteed to exist
            raise KeyError(f"no such item: {item_id}")
        self._publish_projection(projection)
        return projection

    def _publish_projection(self, projection: Projection) -> None:
        if self._bus is not None:
            self._bus.publish(
                Message(topic=TOPIC_ITEM, payload=projection, meta={"item_id": projection.item_id})
            )


# --- helpers -----------------------------------------------------------------

_WAKE_EVENT_KINDS: dict[WakeKind, EventKind] = {
    WakeKind.SNOOZE: EventKind.SNOOZE_WOKE,
    WakeKind.REMINDER: EventKind.REMINDER_FIRED,
}


class _Timers(NamedTuple):
    """What one pass over the log found: what is due, and what is next."""

    snoozes: list[tuple[str, SnoozeInfo]]
    reminders: list[tuple[str, ReminderInfo]]
    next_at: datetime | None


def _require_future(wake_at: datetime, moment: datetime, what: str) -> None:
    """Refuse an instant that is not ahead of `moment`.

    A timer set into the past is due the moment it is written and never stops
    being due, so the wake would fire on every pass. A naive instant is refused
    for the same reason it cannot be compared: nothing knows what it means.
    """
    if wake_at.tzinfo is None:
        raise ValueError(f"the {what} must be timezone-aware")
    if wake_at <= moment:
        raise ValueError(f"the {what} must be in the future")


def _needs_synthetic_watermark(projection: Projection) -> bool:
    """Whether an item that was done needs writing done again at this evaluation.

    Only for an item with nothing outstanding: either it came back on the list
    for triggers that turned out to be answered, or it has never been dismissed
    at all. An item that ends done at a real watermark — closed, merged, already
    marked — keeps that watermark and its place in the archive.
    """
    if projection.reasons or projection.snooze is not None:
        return False
    return (
        projection.state is ItemState.ACTIVE
        or projection.dismissal_watermark is None
    )


_FAR_PAST = datetime.min.replace(tzinfo=timezone.utc)
_FAR_FUTURE = datetime.max.replace(tzinfo=timezone.utc)


def _repository_key(projection: Projection) -> str:
    # No repo sorts last; "￿" is above any owner/name.
    return projection.identity.full_name or "￿"


def _waiting_key(projection: Projection) -> datetime:
    """Longest-waiting first; items nobody is waiting on go last."""
    return projection.waiting_since or _FAR_FUTURE


def _archive_key(projection: Projection) -> datetime:
    return projection.archive_sort_at or _FAR_PAST


def _search_haystack(projection: Projection) -> str:
    """What the search reads on one item: title or TODO text, repository, number,
    author.

    The number appears bare and with a hash, so a typed "#73" matches. The
    fields join on a newline, which nothing typed into the box can cross, so no
    match can straddle two of them. An item with no author derived yet simply
    has no author to match.
    """
    identity = projection.identity
    parts = [
        projection.title,
        projection.text,
        identity.full_name,
        projection.author,
    ]
    if identity.number is not None:
        parts += [str(identity.number), f"#{identity.number}"]
    return "\n".join(part for part in parts if part).lower()


def _matches(
    projection: Projection,
    filters: Filters,
    now: datetime,
    scheme: PriorityScheme = DEFAULT_PRIORITY_SCHEME,
) -> bool:
    if filters.snooze_axis_active:
        # Any snooze value implies done and overrides a conflicting State
        # selection rather than intersecting to nothing. Within the axis the
        # values are alternatives, as on every other axis.
        if projection.state is not ItemState.DONE:
            return False
        snooze = projection.snooze
        selected = (
            (SnoozeFilter.PENDING in filters.snooze and snooze is not None)
            or (SnoozeFilter.PLAIN_DONE in filters.snooze and snooze is None)
            or (
                filters.waking_before is not None
                and snooze is not None
                and snooze.wake_at < filters.waking_before
            )
        )
        if not selected:
            return False
    elif filters.states and projection.state not in filters.states:
        return False

    if filters.reminders:
        # Its own axis and nothing else's: a pending reminder says nothing about
        # state, and a done item holding one with no pending wake is plain done.
        pending = projection.reminder is not None
        if not (
            (ReminderFilter.PENDING in filters.reminders and pending)
            or (ReminderFilter.NONE in filters.reminders and not pending)
        ):
            return False

    if filters.priorities and scheme.level(projection.priority).id not in (
        filters.priorities
    ):
        return False

    if filters.repositories:
        full_name = projection.identity.full_name
        bucket = full_name if full_name is not None else None
        configured = bucket is not None and projection.repo_kind in (
            RepoKind.EXCLUSIVE,
            RepoKind.SHARED,
        )
        selected = (bucket in filters.repositories) if configured else False
        if not selected and projection.repo_kind is RepoKind.EXTERNAL:
            selected = EXTERNAL_REPOSITORY_BUCKET in filters.repositories
        if not selected and projection.repo_kind is RepoKind.TODO:
            # A TODO is in no repository, external included; it has its own bucket.
            selected = TODO_REPOSITORY_BUCKET in filters.repositories
        if not selected:
            return False

    if filters.repo_kinds and projection.repo_kind not in filters.repo_kinds:
        return False

    if filters.item_types and projection.item_type not in filters.item_types:
        return False

    if filters.reasons and not (set(projection.reasons) & filters.reasons):
        return False

    if filters.unread and not projection.unread:
        return False

    if filters.waiting_longer_than is not None:
        waited = projection.waiting_for(now)
        if waited is None or waited < filters.waiting_longer_than:
            return False

    if filters.title_contains:
        if filters.title_contains.lower() not in _search_haystack(projection):
            return False

    return True
