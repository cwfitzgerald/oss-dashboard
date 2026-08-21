"""Projection from an item's event sequence to everything the UI shows.

Pure: same events, same config, same `now` give the same answer. Nothing here
reads or writes the database.

The evaluation is a chronological fold, not a set of independent queries,
because the rules are stateful in time: a trigger contributes only if it is
later than both my last answering action and the dismissal watermark, and the
priority reset depends on *how* an item became active.

The two dismissal watermarks read differently. One I wrote is a point in time
and settles everything at or before it. A synthetic one is a point in the log
and settles only what the tool had already recorded, so activity a later refresh
reaches back and finds re-opens the question.

Priority is an identifier and nothing more. The fold reads the configuration
once, for the level a reset lands on and the level a bot's pull request enters
at; what a level is *called*, what colour it draws in and where it sorts are
resolved against the configuration wherever the projection is consumed. That is
what lets a level be renamed, recoloured or removed without touching the log.

Making an item active again takes back the done that preceded it. The watermark
event stays in the log and in the history; the fold simply reads it as if it had
never been written, which is what lets the reasons and the clock come back
exactly as they were.

Membership is asymmetric with the reasons. A trigger puts the item on the list;
answering it removes the reason pill and the waiting clock but leaves the item
where it is. An item leaves the list only when I mark it done, snooze it, or it
closes or merges, so an active item with everything answered stays active with
no reasons and no clock.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .config import DEFAULT_PRIORITY_ID, Config
from .events import (
    ARCHIVE_SORT_KINDS,
    DISMISSAL_KINDS,
    REMINDER_ENDING_KINDS,
    SNOOZE_ENDING_KINDS,
    UNREAD_RAISING_KINDS,
    AttentionReason,
    Event,
    EventKind,
    ItemIdentity,
    ItemState,
    ItemType,
    RepoKind,
    ReviewDecision,
)

__all__ = [
    "REASON_ORDER",
    "SELF_ANSWERED_ONLY",
    "Projection",
    "ReminderInfo",
    "SnoozeInfo",
    "Trigger",
    "evaluate",
    "reason_order",
    "reminder_in_force",
    "snooze_in_force",
]

#: Display order for reasons, so a row renders them the same way every time.
REASON_ORDER: tuple[AttentionReason, ...] = (
    AttentionReason.REVIEW_REQUESTED,
    AttentionReason.ASSIGNED,
    AttentionReason.MENTIONED,
    AttentionReason.THREAD_REPLY,
    AttentionReason.WATCHED_ACTIVITY,
    AttentionReason.MANUALLY_ADDED,
    AttentionReason.REMINDER,
    AttentionReason.EXCLUSIVE_SWEEP,
    AttentionReason.AUTHORED,
)


def reason_order(reason: AttentionReason) -> int:
    return REASON_ORDER.index(reason)


#: Reasons my GitHub activity does not answer. The exclusive sweep and authored
#: survive because I am still the one who has to move the item; a manual add and
#: a reminder survive because anything I put on the list stays there until I
#: mark it done. All are answered by the item closing or by marking it done,
#: which move the watermark.
SELF_ANSWERED_ONLY: frozenset[AttentionReason] = frozenset(
    {
        AttentionReason.EXCLUSIVE_SWEEP,
        AttentionReason.AUTHORED,
        AttentionReason.MANUALLY_ADDED,
        AttentionReason.REMINDER,
    }
)


@dataclass(frozen=True, slots=True)
class Trigger:
    """One unanswered event that put the item on the list."""

    reason: AttentionReason
    occurred_at: datetime
    natural_key: str | None = None


@dataclass(frozen=True, slots=True)
class SnoozeInfo:
    """A snooze that has not woken yet."""

    snoozed_at: datetime
    wake_at: datetime
    preserved_priority: str

    def is_due(self, now: datetime) -> bool:
        return now >= self.wake_at


@dataclass(frozen=True, slots=True)
class ReminderInfo:
    """A reminder that has neither fired nor been cancelled.

    Marking the item done does not end one: a reminder guarantees a return, so
    it fires on a done item and brings it back. Nor does a snooze hold it off —
    it fires through one, and the snooze's remaining suppression ends with it.
    """

    set_at: datetime
    wake_at: datetime
    also_snooze: bool = False

    def is_due(self, now: datetime) -> bool:
        return now >= self.wake_at


@dataclass(frozen=True, slots=True)
class Projection:
    """Everything derived about one item at one instant."""

    item_id: str
    identity: ItemIdentity
    state: ItemState
    reasons: tuple[AttentionReason, ...]
    triggers: tuple[Trigger, ...]
    #: The identifier of a configured level. Resolve it through the
    #: `PriorityScheme` to get a name, colours or a sort rank; an identifier no
    #: level claims any more resolves as the default.
    priority: str
    repo_kind: RepoKind
    dismissal_watermark: datetime | None
    waiting_since: datetime | None
    snooze: SnoozeInfo | None
    archive_sort_at: datetime | None
    title: str | None
    url: str | None
    author: str | None
    created_at: datetime | None
    is_open: bool
    is_mine: bool
    text: str | None = None
    #: Filled from `github.item_created` when the identity did not carry one.
    observed_item_type: ItemType | None = None
    #: What `tool.item_added` claimed, which for a URL add is a guess: GitHub
    #: redirects a pull request to `/issues/N`. Last resort, behind anything
    #: observed.
    added_item_type: ItemType | None = None
    #: A closed item whose close came from `github.merged`. Reopening clears it.
    is_merged: bool = False
    #: A reminder still waiting to fire. Independent of `snooze`; an item can
    #: hold both, which is what the remind-me "also snooze" switch writes.
    reminder: ReminderInfo | None = None
    #: Where the review stands, as the last metadata observation described it.
    #: None for an issue, for a TODO, and for a pull request nobody has decided
    #: on yet.
    review_decision: ReviewDecision | None = None
    #: A pull request nobody has been asked to look at yet. False for an issue
    #: and for a TODO. Read only while the item is open: closing or merging a
    #: draft settles it like any other item.
    is_draft: bool = False
    #: Someone else's observed activity outran my last read of the item, or no
    #: read was ever written: a newly tracked item is unread until its first.
    unread: bool = True

    @property
    def item_type(self) -> ItemType | None:
        """PR / issue / TODO, or None for a GitHub item not yet fetched."""
        return (
            self.identity.item_type or self.observed_item_type or self.added_item_type
        )

    @property
    def is_active(self) -> bool:
        return self.state is ItemState.ACTIVE

    def waiting_for(self, now: datetime) -> timedelta | None:
        """How long someone has been waiting on me, or None if nobody is."""
        if self.waiting_since is None:
            return None
        return now - self.waiting_since


# --- the fold ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Pending:
    """A trigger plus the part of its source event the fold still needs.

    `reviewer` is the login, or `team:owner/slug`, a review request named. A
    withdrawal retires the request it names and leaves the others standing;
    events written before the field existed carry None and retire as a group.
    """

    trigger: Trigger
    reviewer: str | None = None
    #: Log position of the source event, or None for one never written. A
    #: synthetic watermark settles by log order, so it needs to know this.
    seq: int | None = None

    @property
    def reason(self) -> AttentionReason:
        return self.trigger.reason

    @property
    def occurred_at(self) -> datetime:
        return self.trigger.occurred_at


@dataclass
class _State:
    #: The repo's kind as of this point in the fold. Starts at what the
    #: configuration says now, and moves with each recorded kind change, so an
    #: item swept before a repo went shared keeps its place on the list while
    #: losing the pill.
    #:
    #: This is what arms the sweep, and it is why a repository leaving the
    #: configuration does not disarm one: removal records nothing, so the
    #: `tool.repo_kind_changed` that armed the sweep still stands here.
    repo_kind: RepoKind = RepoKind.TODO
    #: What the configuration says right now, which removal does change. Only a
    #: reopen reads it: arming afresh needs the repo to be exclusive today, while
    #: a sweep already standing holds like any other standing reason.
    live_repo_kind: RepoKind = RepoKind.TODO
    watermark: datetime | None = None
    #: Set only when the watermark was written synthetically, in which case it
    #: settles by log order rather than by time.
    watermark_seq: int | None = None
    watermark_event_at: datetime | None = None
    my_cutoff: datetime | None = None
    triggers: list[_Pending] = field(default_factory=list)
    priority: str = DEFAULT_PRIORITY_ID
    #: Where the next entry onto the list lands. The configured default, except
    #: for the *first* entry of a bot's pull request with no priority history,
    #: which lands at the bot level. Every entry after that one, and every
    #: `tool.priority_changed`, puts it back to the default: the document gives
    #: the bot level to an item first tracked, and every reset to the default.
    entry_priority: str = DEFAULT_PRIORITY_ID
    default_priority: str = DEFAULT_PRIORITY_ID
    #: The level a bot's pull request enters at, or None when no level is marked.
    bot_priority: str | None = None
    bot_logins: frozenset[str] = frozenset()
    priority_changed_at: datetime | None = None
    snooze: SnoozeInfo | None = None
    reminder: ReminderInfo | None = None
    is_open: bool = True
    is_merged: bool = False
    is_mine: bool = False
    created_at: datetime | None = None
    reopened_at: datetime | None = None
    assigned: bool = False
    participated: bool = False
    author: str | None = None
    title: str | None = None
    url: str | None = None
    text: str | None = None
    review_decision: ReviewDecision | None = None
    is_draft: bool = False
    #: My last read of the item, and the last observed act by someone else.
    #: `unread` is the second outrunning the first; no read at all is unread.
    last_read_at: datetime | None = None
    last_observed_at: datetime | None = None
    last_tool_action_at: datetime | None = None
    identity_item_type: ItemType | None = None
    observed_item_type: ItemType | None = None
    added_item_type: ItemType | None = None
    on_list: bool = False

    @property
    def item_type(self) -> ItemType | None:
        """Same precedence as `Projection.item_type`."""
        return self.identity_item_type or self.observed_item_type or self.added_item_type

    def add_trigger(self, pending: _Pending) -> None:
        if not self.on_list:
            # A done -> active transition resets priority to the entry level.
            # The snooze wake is the exception and is handled where it is applied.
            self.priority = self.entry_priority
            self.priority_changed_at = None
            # The bot level is where a bot's pull request lands when it is first
            # tracked, and nowhere else: this entry has now happened, so every
            # reset after it lands on the configured default.
            self.entry_priority = self.default_priority
        self.triggers.append(pending)
        self.on_list = True

    def answer_triggers(self, *, keep: frozenset[AttentionReason] = frozenset()) -> None:
        """Drop the answered triggers. Membership is untouched."""
        self.triggers[:] = [p for p in self.triggers if p.reason in keep]

    def leave_list(self) -> None:
        """Take the item off the list and drop every trigger with it."""
        self.triggers.clear()
        self.on_list = False


def evaluate(
    identity: ItemIdentity,
    events: Sequence[Event],
    config: Config,
    now: datetime,
) -> Projection:
    """Project one item's event sequence onto its current state.

    `events` may arrive in any order; they are sorted by `occurred_at` then
    `seq` before folding.
    """
    ordered = sorted(events, key=lambda e: (e.occurred_at, e.seq or 0))
    repo_kind = config.repo_kind_for(identity.owner, identity.repo)
    # The two config-derived inputs the fold needs, read here and not inside it:
    # which level a reset lands on, and which one a bot's pull request enters at.
    scheme = config.priority_scheme
    state = _State(
        repo_kind=repo_kind,
        live_repo_kind=repo_kind,
        identity_item_type=identity.item_type,
        priority=scheme.default_id,
        entry_priority=scheme.default_id,
        default_priority=scheme.default_id,
        bot_priority=scheme.bot_id,
        bot_logins=frozenset(login.lower() for login in scheme.bot_logins),
    )
    rescinded = _rescinded_dismissals(ordered)

    for event in _with_reminder_fires(list(_with_snooze_wakes(ordered, now)), now):
        _apply(state, event, rescinded)

    state.triggers.sort(key=lambda p: (p.occurred_at, reason_order(p.reason)))
    triggers = tuple(pending.trigger for pending in state.triggers)

    suppressed = state.snooze is not None
    active = state.on_list and not suppressed
    reasons = tuple(sorted({t.reason for t in triggers}, key=reason_order))
    waiting_since = min((t.occurred_at for t in triggers), default=None)

    return Projection(
        item_id=identity.item_id,
        identity=identity,
        state=ItemState.ACTIVE if active else ItemState.DONE,
        reasons=reasons,
        triggers=triggers,
        priority=state.priority,
        # What the configuration says today, which is what the filters mean by
        # it. `state.repo_kind` is a fold variable and can trail behind it.
        repo_kind=repo_kind,
        dismissal_watermark=state.watermark,
        waiting_since=waiting_since,
        snooze=state.snooze,
        archive_sort_at=state.last_tool_action_at or state.watermark_event_at,
        title=state.title,
        url=state.url,
        author=state.author,
        created_at=state.created_at,
        is_open=state.is_open,
        is_mine=state.is_mine,
        text=state.text,
        observed_item_type=state.observed_item_type,
        added_item_type=state.added_item_type,
        is_merged=state.is_merged,
        reminder=state.reminder,
        review_decision=state.review_decision,
        is_draft=state.is_draft,
        unread=state.last_read_at is None
        or (
            state.last_observed_at is not None
            and state.last_observed_at > state.last_read_at
        ),
    )


def _rescinded_dismissals(events: Sequence[Event]) -> frozenset[str]:
    """The dismissal watermarks a later reactivation takes back, by natural key.

    Making an item active again rescinds the most recent watermark before it and
    only that one: the item re-evaluates as if that done had never been pressed.
    Earlier watermarks are untouched, and a second reactivation with no done in
    between rescinds nothing, because the done it would have taken back is
    already gone.

    Computed up front over the whole sequence rather than during the fold, so
    which watermark each reactivation cancels does not depend on the fold's own
    earlier decisions.
    """
    out: set[str] = set()
    latest: Event | None = None
    for event in events:
        if event.kind in DISMISSAL_KINDS:
            latest = event
        elif event.kind is EventKind.MADE_ACTIVE:
            if latest is not None:
                out.add(latest.natural_key)
                latest = None
    return frozenset(out)


def _with_snooze_wakes(events: Sequence[Event], now: datetime) -> Iterator[Event]:
    """Yield the events with a virtual wake spliced in at its wake time.

    A snooze wake is evaluated locally against the clock, so a snoozed item
    returns to active the moment its timer passes — whether or not anything has
    written a `tool.snooze_woke` event yet.

    Only the snooze still in force gets one. A snooze that was superseded — by a
    re-snooze, a wake, a dismissal, a reactivation, or a reminder firing through
    it — is over, and reviving its wake would cancel whatever replaced it.
    """
    source = _live_snooze(events)
    wake_at = (
        None if source is None else _payload_time(source.payload.get("wake_at"))
    )
    if source is None or wake_at is None or wake_at > now:
        yield from events
        return

    wake = _virtual_wake(source, wake_at)
    snoozed = False
    emitted = False
    for event in events:
        if snoozed and not emitted and wake_at <= event.occurred_at:
            yield wake
            emitted = True
        yield event
        if event is source:
            snoozed = True
    if not emitted:
        yield wake


def snooze_in_force(events: Sequence[Event]) -> SnoozeInfo | None:
    """The snooze still standing at the end of `events`, due or not.

    What the local timer reads. It is the same scan the fold runs, so evaluation
    and the wake schedule cannot disagree about which snooze is the live one.
    `events` must be in log order.
    """
    source = _live_snooze(events)
    if source is None:
        return None
    wake_at = _payload_time(source.payload.get("wake_at"))
    if wake_at is None:
        return None
    return SnoozeInfo(
        snoozed_at=source.occurred_at,
        wake_at=wake_at,
        preserved_priority=_payload_priority(
            source.payload.get("priority"), DEFAULT_PRIORITY_ID
        ),
    )


def reminder_in_force(events: Sequence[Event]) -> ReminderInfo | None:
    """The reminder still standing at the end of `events`, due or not.

    Same contract as `snooze_in_force`.
    """
    source = _live_reminder(events)
    if source is None:
        return None
    wake_at = _payload_time(source.payload.get("wake_at"))
    if wake_at is None:
        return None
    return ReminderInfo(
        set_at=source.occurred_at,
        wake_at=wake_at,
        also_snooze=bool(source.payload.get("also_snooze", False)),
    )


def _live_snooze(events: Sequence[Event]) -> Event | None:
    """The `tool.snoozed` event still standing at the end of `events`."""
    source: Event | None = None
    for event in events:
        if event.kind is EventKind.SNOOZED:
            source = event
        elif event.kind in SNOOZE_ENDING_KINDS:
            source = None
    return source


def _virtual_wake(snooze_event: Event, wake_at: datetime) -> Event:
    return Event(
        item_id=snooze_event.item_id,
        kind=EventKind.SNOOZE_WOKE,
        occurred_at=wake_at,
        natural_key=f"virtual:{snooze_event.natural_key}",
        seq=snooze_event.seq,
        payload={"snooze_key": snooze_event.natural_key, "virtual": True},
    )


def _with_reminder_fires(events: Sequence[Event], now: datetime) -> Iterator[Event]:
    """Yield the events with a virtual fire spliced in at the reminder's time.

    Same local-clock reasoning as a snooze wake: a reminder is due the moment
    its instant passes, whether or not the timer has written the event yet.

    The fire goes after everything sharing that instant, a snooze wake included,
    so a reminder set alongside a snooze for the same time reads the item as the
    wake left it: the reminder reason arms either way, and the Triage reset
    follows whether anything was still unanswered underneath.
    """
    source = _live_reminder(events)
    fire_at = None if source is None else _payload_time(source.payload.get("wake_at"))
    if source is None or fire_at is None or fire_at > now:
        yield from events
        return

    fire = _virtual_fire(source, fire_at)
    was_set = False
    emitted = False
    for event in events:
        if was_set and not emitted and fire_at < event.occurred_at:
            yield fire
            emitted = True
        yield event
        if event is source:
            was_set = True
    if not emitted:
        yield fire


def _live_reminder(events: Sequence[Event]) -> Event | None:
    """The `tool.reminder_set` still standing at the end of `events`.

    A later set supersedes an earlier one; firing or cancelling ends it. Nothing
    else does — marking the item done leaves the reminder to fire.
    """
    source: Event | None = None
    for event in events:
        if event.kind is EventKind.REMINDER_SET:
            source = event
        elif event.kind in REMINDER_ENDING_KINDS:
            source = None
    return source


def _virtual_fire(reminder_event: Event, fire_at: datetime) -> Event:
    return Event(
        item_id=reminder_event.item_id,
        kind=EventKind.REMINDER_FIRED,
        occurred_at=fire_at,
        natural_key=f"virtual:{reminder_event.natural_key}",
        seq=reminder_event.seq,
        payload={"reminder_key": reminder_event.natural_key, "virtual": True},
    )


def _apply(state: _State, event: Event, rescinded: frozenset[str] = frozenset()) -> None:
    kind = event.kind
    at = event.occurred_at
    dismisses = kind in DISMISSAL_KINDS and event.natural_key not in rescinded
    taken_back = kind in DISMISSAL_KINDS and not dismisses

    # A rescinded done is read as if it had never been pressed, so it does not
    # place the item in the archive either.
    if kind in ARCHIVE_SORT_KINDS and not taken_back:
        state.last_tool_action_at = at

    # Someone else's act on GitHub stands the item unread; mine does not, and a
    # metadata move says nothing about who acted.
    if kind in UNREAD_RAISING_KINDS and not event.by_me:
        state.last_observed_at = at

    match kind:
        case EventKind.ITEM_CREATED:
            state.created_at = at
            state.is_mine = event.by_me
            state.author = event.actor
            state.title = event.payload.get("title", state.title)
            state.url = event.payload.get("url", state.url)
            state.observed_item_type = _payload_item_type(
                event.payload.get("item_type"), state.observed_item_type
            )
            if event.by_me:
                state.participated = True
            # Before anything can put the item on the list, so the first entry
            # already knows the pull request is a bot's.
            _apply_bot_entry(state, event)
            _arm_sweep(state, event)
            _arm_authored(state, event)

        case EventKind.ITEM_METADATA:
            if "title" in event.payload:
                state.title = event.payload["title"]
            if "url" in event.payload:
                state.url = event.payload["url"]
            # An event that makes no claim leaves the standing one alone; one
            # that claims nothing withdraws it. The latest observation wins.
            if "review_decision" in event.payload:
                state.review_decision = _payload_review_decision(
                    event.payload["review_decision"]
                )
            if "is_draft" in event.payload:
                state.is_draft = event.payload["is_draft"] is True
            state.observed_item_type = _payload_item_type(
                event.payload.get("item_type"), state.observed_item_type
            )

        case EventKind.COMMENT | EventKind.REVIEW:
            if event.by_me:
                state.participated = True
                _my_action(state, at)
            else:
                # Someone else spoke. In a thread I took part in that is a
                # reply; in one I only watch it is still activity on an item
                # that reached my list, so it returns under its own reason.
                if state.participated:
                    _trigger(state, AttentionReason.THREAD_REPLY, at, event)
                else:
                    _trigger(state, AttentionReason.WATCHED_ACTIVITY, at, event)
                if state.assigned and _is_author(state, event):
                    _trigger(state, AttentionReason.ASSIGNED, at, event)

        case EventKind.PUSHED:
            if event.by_me:
                _my_action(state, at)
            elif state.assigned:
                _trigger(state, AttentionReason.ASSIGNED, at, event)

        case EventKind.REVIEW_REQUESTED:
            _trigger(state, AttentionReason.REVIEW_REQUESTED, at, event)

        case EventKind.REVIEW_REQUEST_REMOVED:
            _drop_review_request(state, _reviewer(event))

        case EventKind.ASSIGNED:
            state.assigned = True
            _trigger(state, AttentionReason.ASSIGNED, at, event)

        case EventKind.UNASSIGNED:
            state.assigned = False
            _drop(state, AttentionReason.ASSIGNED)

        case EventKind.MENTIONED:
            _trigger(state, AttentionReason.MENTIONED, at, event)

        case EventKind.CLOSED | EventKind.MERGED:
            state.is_open = False
            # A merge often also reports a close; the merge is what it was.
            state.is_merged = state.is_merged or kind is EventKind.MERGED
            if event.by_me:
                state.my_cutoff = at
            if dismisses:
                _mark_done(state, event)

        case EventKind.REOPENED:
            state.is_open = True
            state.is_merged = False
            state.reopened_at = at
            _arm_sweep(state, event, rearm=True)
            _arm_authored(state, event, rearm=True)

        case EventKind.ITEM_ADDED:
            state.text = event.payload.get("text", state.text)
            state.title = event.payload.get("title", state.title)
            state.url = event.payload.get("url", state.url)
            state.added_item_type = _payload_item_type(
                event.payload.get("item_type"), state.added_item_type
            )
            _trigger(state, AttentionReason.MANUALLY_ADDED, at, event)

        case EventKind.MADE_ACTIVE:
            # The done this takes back is already neutralised, so anything it
            # had settled is standing again. Putting an item back on the list
            # also cancels the snooze that took it off; otherwise it would sink
            # again until the old wake time.
            #
            # The priority comes back with everything else the rescind restores,
            # so this entry is the one that does not reset. Held across the
            # entry itself, because `add_trigger` resets on any other.
            priority = state.priority
            priority_changed_at = state.priority_changed_at
            state.snooze = None
            if state.triggers:
                # Surviving triggers carry the reasons and the clock; the
                # reactivation is not a reason of its own beside them.
                state.on_list = True
            else:
                _reactivate(state, at, event)
            state.priority = priority
            state.priority_changed_at = priority_changed_at

        case EventKind.MARKED_DONE:
            # Marking done reads the item too; a later rescind restores the
            # item, not the fact I looked at it.
            state.last_read_at = at
            if dismisses:
                _mark_done(state, event)

        case EventKind.MARKED_READ:
            state.last_read_at = at

        case EventKind.KEPT_UNREAD:
            state.last_read_at = None

        case EventKind.SYNTHETIC_DONE:
            # The tool wrote this, so it settles only what the tool had already
            # recorded: by log order, not by time.
            if dismisses:
                _mark_done(state, event, by_log_order=True)

        case EventKind.SNOOZED:
            # Snoozing does not advance the watermark and does not clear the
            # triggers: the item returns carrying its original reasons.
            wake_at = _payload_time(event.payload.get("wake_at"))
            if wake_at is not None:
                state.snooze = SnoozeInfo(
                    snoozed_at=at,
                    wake_at=wake_at,
                    preserved_priority=_payload_priority(
                        event.payload.get("priority"), state.priority
                    ),
                )

        case EventKind.SNOOZE_WOKE:
            _wake_snooze(state)

        case EventKind.REMINDER_SET:
            wake_at = _payload_time(event.payload.get("wake_at"))
            if wake_at is not None:
                state.reminder = ReminderInfo(
                    set_at=at,
                    wake_at=wake_at,
                    also_snooze=bool(event.payload.get("also_snooze", False)),
                )

        case EventKind.REMINDER_CANCELLED:
            state.reminder = None

        case EventKind.REMINDER_FIRED:
            state.reminder = None
            _fire_reminder(state, event)

        case EventKind.REPO_KIND_CHANGED:
            # The kind moves from here on. Exclusive arms the sweep on what is
            # already tracked — this event is later in the log than a watermark
            # written while the repo was still shared, so it reaches items the
            # tool had settled — and anything else retires the pill.
            state.repo_kind = _payload_repo_kind(event.payload.get("kind")) or (
                state.repo_kind
            )
            if state.repo_kind is RepoKind.EXCLUSIVE:
                _arm_sweep(state, event, since=state.reopened_at or state.created_at)
            else:
                _drop(state, AttentionReason.EXCLUSIVE_SWEEP)

        case EventKind.PRIORITY_CHANGED:
            state.priority = _payload_priority(
                event.payload.get("priority"), state.priority
            )
            state.priority_changed_at = at
            # The item now has priority history, so the bot level has had its
            # say: every reset from here lands on the configured default.
            state.entry_priority = state.default_priority


def _is_author(state: _State, event: Event) -> bool:
    """Whether this activity came from the item's author.

    Falls back to True when either login is unknown, which keeps an assignment
    armed rather than silently dropping it.
    """
    if state.author is None or event.actor is None:
        return True
    return state.author.lower() == event.actor.lower()


def _my_action(state: _State, at: datetime) -> None:
    """A review, comment, or push by me — or a close/merge, handled separately.

    Answers every outstanding trigger at once; the tool does not match actions to
    the specific requests they satisfy. `SELF_ANSWERED_ONLY` reasons are the
    exception: activity does not answer them, only the item closing or my
    marking it done.

    Answering settles the reason pills and the waiting clock, and gates whether a
    done item returns. It never takes the item off the list.
    """
    state.my_cutoff = at
    state.answer_triggers(keep=SELF_ANSWERED_ONLY)


def _mark_done(state: _State, event: Event, *, by_log_order: bool = False) -> None:
    """Take the item off the list at a watermark. Any snooze ends with it.

    A done item is done however it got there: an item marked, closed or merged
    while asleep has no wake left to come. A pending reminder is not ended: it
    guarantees a return, and fires on a done item.

    `by_log_order` is the synthetic case. The tool wrote that watermark from
    what it had recorded at the time, so it settles only that: a trigger from an
    event discovered afterwards outlives it, even though it happened earlier.
    """
    at = event.occurred_at
    state.watermark = at if state.watermark is None else max(state.watermark, at)
    state.watermark_event_at = at
    state.watermark_seq = event.seq if by_log_order else None
    state.snooze = None
    settled = state.watermark_seq
    if settled is None:
        state.leave_list()
        return
    state.triggers[:] = [
        pending
        for pending in state.triggers
        if pending.seq is not None and pending.seq > settled
    ]
    state.on_list = bool(state.triggers)


def _after_watermark(state: _State, event: Event) -> bool:
    """Whether the watermark still standing leaves this event to count.

    A watermark I wrote — marked done, closed, merged — is a point in time, so
    everything at or before it is settled. A synthetic one is a point in the
    log, so an event recorded after it counts however long ago it happened. An
    event with no log position falls back to time, which is all a projection run
    over unwritten events has.
    """
    if state.watermark is None:
        return True
    if state.watermark_seq is not None and event.seq is not None:
        return event.seq > state.watermark_seq
    return event.occurred_at > state.watermark


def _trigger(state: _State, reason: AttentionReason, at: datetime, event: Event) -> None:
    if not _after_watermark(state, event):
        return
    if state.my_cutoff is not None and at <= state.my_cutoff:
        return
    state.add_trigger(
        _Pending(
            trigger=Trigger(
                reason=reason, occurred_at=at, natural_key=event.natural_key
            ),
            reviewer=_reviewer(event),
            seq=event.seq,
        )
    )


def _reactivate(state: _State, at: datetime, event: Event) -> None:
    """The fallback reason, for a reactivation the rescind left nothing behind.

    Unconditional where `_trigger` is not: I pressed this, so it lands whatever
    the watermark or my own last action says. The clock runs from this moment,
    because nothing older is waiting.
    """
    state.add_trigger(
        _Pending(
            trigger=Trigger(
                reason=AttentionReason.MANUALLY_ADDED,
                occurred_at=at,
                natural_key=event.natural_key,
            ),
            seq=event.seq,
        )
    )


def _wake_snooze(state: _State) -> None:
    """End the snooze in force, if there is one.

    Restores the priority held when snoozed, unless I changed it explicitly
    while the item was asleep. Waking is an entry, so it asks the entry question
    again: the item returns if its triggers are still unanswered, and wakes
    quietly into done if I dealt with them while it slept.
    """
    if state.snooze is None:
        return
    snoozed_at = state.snooze.snoozed_at
    preserved = state.snooze.preserved_priority
    state.snooze = None
    if state.priority_changed_at is None or state.priority_changed_at < snoozed_at:
        state.priority = preserved
    state.on_list = bool(state.triggers)


def _fire_reminder(state: _State, event: Event) -> None:
    """A reminder coming due. Nothing holds it back: not the dismissal
    watermark, not my own activity, not a standing snooze — it is a return I
    asked for, and the snooze's remaining suppression ends with it.

    The reason arms every time, on a done item and on one I can already see.

    Ending the snooze first is what decides the priority, because it is what
    reveals the item underneath the suppression. A fire that brings the item
    back from done is an entry and resets to Triage; one that lands on an item
    already active leaves the priority alone. `add_trigger` draws exactly that
    line, so both cases fall out of it.
    """
    _wake_snooze(state)
    state.add_trigger(
        _Pending(
            trigger=Trigger(
                reason=AttentionReason.REMINDER,
                occurred_at=event.occurred_at,
                natural_key=event.natural_key,
            ),
            seq=event.seq,
        )
    )


def _drop(state: _State, reason: AttentionReason) -> None:
    """Withdraw a standing reason — the request was removed, or I was unassigned.

    Observed activity, so it retires the pill and its share of the clock without
    taking the item off the list.
    """
    state.triggers[:] = [p for p in state.triggers if p.reason is not reason]


def _drop_review_request(state: _State, reviewer: str | None) -> None:
    """Withdraw the review request a removal names, and only that one.

    Two reviewers asking means two pending requests; one of them withdrawing
    must not retire the other's pill or its clock. A removal that names nobody,
    or a pending request recorded before the field existed, has nothing to match
    on and retires as a group.
    """
    if reviewer is None:
        _drop(state, AttentionReason.REVIEW_REQUESTED)
        return
    state.triggers[:] = [
        p
        for p in state.triggers
        if p.reason is not AttentionReason.REVIEW_REQUESTED
        or p.reviewer not in (None, reviewer)
    ]


def _reviewer(event: Event) -> str | None:
    """Who a review request names: a login, or `team:owner/slug` for a team."""
    raw = event.payload.get("reviewer")
    if not isinstance(raw, str) or not raw.strip():
        return None
    return raw.strip().lower()


def _apply_bot_entry(state: _State, event: Event) -> None:
    """Land a bot-authored item at the bot level rather than the default.

    Issues as well as pull requests: a bot opens both, and the level is about
    who wrote the thing, not what shape it is.

    Only when a level is marked the bot level, and only while the item has no
    priority history — a `tool.priority_changed` anywhere in the log overrides
    it, whichever way it went.

    Only the item's first entry, too. The bot level belongs to an item first
    tracked with no priority history, and every reset lands on the default, so
    an item that went done and came back lands on the default like anything else.

    A bot is an author GitHub marks as an app account, which the creation event
    records, or one whose login is in the configured list for bots that are
    plain user accounts. An item whose creation carries neither — a log written
    before the field existed, or an item no refresh has described — is simply
    not a bot's, and lands at the default like everything else.
    """
    if state.bot_priority is None:
        return
    is_app_account = bool(event.payload.get("author_is_bot", False))
    if not is_app_account and not _is_bot_login(state, event.actor):
        return
    state.entry_priority = state.bot_priority
    if state.priority_changed_at is None:
        state.priority = state.bot_priority


def _is_bot_login(state: _State, login: str | None) -> bool:
    return bool(login) and login.lower() in state.bot_logins


def _arm_sweep(
    state: _State,
    event: Event,
    *,
    since: datetime | None = None,
    rearm: bool = False,
) -> None:
    """Arm the exclusive sweep: open in an exclusive repo, and not mine.

    `event` is what arms it — the item's creation, its reopen, or the repo
    becoming exclusive — and is what the dismissal watermark is measured
    against. `since` is where the waiting clock starts, which for a repo that
    only just became exclusive is still the item's creation.

    `rearm` moves the clock to this event when a sweep is already standing,
    which is what a reopen does: the clock runs from the most recent reopen, and
    a rescinded close can leave the creation's sweep in place to be replaced.
    A reopen is arming afresh, so it reads the configuration as it stands today:
    a repository that has since been removed reads external, and a reopen in it
    raises nothing.

    Deliberately ignores my-action cutoff. It respects only the dismissal
    watermark, because closing or marking done are the only things that answer it.
    """
    kind = state.live_repo_kind if rearm else state.repo_kind
    if kind is not RepoKind.EXCLUSIVE or state.is_mine or not state.is_open:
        return
    if not _after_watermark(state, event):
        return
    if any(p.reason is AttentionReason.EXCLUSIVE_SWEEP for p in state.triggers):
        if not rearm:
            return
        _drop(state, AttentionReason.EXCLUSIVE_SWEEP)
    state.add_trigger(
        _Pending(
            Trigger(
                reason=AttentionReason.EXCLUSIVE_SWEEP,
                occurred_at=since or event.occurred_at,
            ),
            seq=event.seq,
        )
    )


def _arm_authored(state: _State, event: Event, *, rearm: bool = False) -> None:
    """Arm the authored reason: an open pull request I wrote.

    `event` is the creation or the reopen, and its instant is where the waiting
    clock starts. `rearm` replaces a standing trigger so a reopen moves the
    clock, the same way the sweep's does.

    Like the sweep, ignores my-action cutoff and respects only the dismissal
    watermark: my own pushes never answer my own pull request.
    """
    if not state.is_mine or not state.is_open:
        return
    if state.item_type is not ItemType.PR:
        return
    if not _after_watermark(state, event):
        return
    if any(p.reason is AttentionReason.AUTHORED for p in state.triggers):
        if not rearm:
            return
        _drop(state, AttentionReason.AUTHORED)
    state.add_trigger(
        _Pending(
            Trigger(
                reason=AttentionReason.AUTHORED,
                occurred_at=event.occurred_at,
            ),
            seq=event.seq,
        )
    )


def _payload_time(raw: object) -> datetime | None:
    """An instant from a payload, always timezone-aware.

    A value without an offset is read as UTC, the way the store reads a stored
    timestamp. A naive one reaching the comparisons below would fail every
    projection of the item, not just this field.
    """
    moment: datetime | None = None
    if isinstance(raw, datetime):
        moment = raw
    elif isinstance(raw, str):
        try:
            moment = datetime.fromisoformat(raw)
        except ValueError:
            return None
    if moment is None:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _payload_item_type(raw: object, fallback: ItemType | None) -> ItemType | None:
    if isinstance(raw, ItemType):
        return raw
    if isinstance(raw, str):
        try:
            return ItemType(raw)
        except ValueError:
            return fallback
    return fallback


def _payload_review_decision(raw: object) -> ReviewDecision | None:
    """A value the log does not recognise reads as no decision, not as an error."""
    if isinstance(raw, ReviewDecision):
        return raw
    if isinstance(raw, str):
        try:
            return ReviewDecision(raw)
        except ValueError:
            return None
    return None


def _payload_repo_kind(raw: object) -> RepoKind | None:
    if isinstance(raw, RepoKind):
        return raw
    if isinstance(raw, str):
        try:
            return RepoKind(raw)
        except ValueError:
            return None
    return None


def _payload_priority(raw: object, fallback: str) -> str:
    """The level identifier a payload names, whatever the configuration says.

    Deliberately unvalidated: an identifier belonging to a level I have since
    removed is kept exactly as written, and reads as the default only where the
    projection is displayed. Nothing in the log is ever rewritten.
    """
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return fallback
