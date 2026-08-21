"""GitHub's answers, turned into events.

Pure: dictionaries in, `Event` objects out. Nothing here fetches, nothing here
writes, and every function is total on the shapes GitHub actually returns —
including the null reviewers, null commit authors and missing timestamps it
returns in practice.

Two rules govern everything below.

`occurred_at` is always GitHub's timestamp, never "now". An event recorded three
refreshes late still sorts where it belongs.

`by_me` is set here and nowhere else, by comparing the actor's login to the
viewer login fetched once per refresh. It is the only "was this me" signal the
evaluator sees.

Natural keys use genuinely stable ids so a repeated refresh appends nothing:
a comment, review or timeline event keys off its own node id. Close, merge and
reopen key off the *item's* node id plus the instant, because the same close is
visible both as a timeline event (which knows who did it) and as a field on the
item (which does not) — one key means the richer of the two wins and the other
is dropped as a duplicate.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from ..events import (
    Event,
    EventKind,
    ItemIdentity,
    ItemType,
    ReviewDecision,
    github_event,
    github_natural_key,
)

__all__ = [
    "TEAM_REVIEWER_PREFIX",
    "ItemSnapshot",
    "NotificationTrigger",
    "TeamMention",
    "dedupe",
    "events_from_snapshot",
    "events_from_timeline",
    "newest_timeline_moment",
    "parse_item_node",
    "parse_notification",
    "parse_subject_url",
    "parse_timestamp",
    "reviewer_name",
    "team_mention_event",
    "team_reviewer_slug",
    "timeline_moment",
    "unattributed_team_request",
]

#: `subject.type` values that name an item this app tracks.
_TRACKED_SUBJECT_TYPES: frozenset[str] = frozenset({"Issue", "PullRequest"})


def parse_timestamp(raw: object) -> datetime | None:
    """GitHub's ISO-8601, as a tz-aware UTC datetime. None stays None."""
    if isinstance(raw, datetime):
        moment = raw
    elif isinstance(raw, str) and raw.strip():
        text = raw.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _is_me(login: str | None, viewer: str) -> bool:
    return login is not None and login.lower() == viewer.lower()


def _login(raw: object) -> str | None:
    if isinstance(raw, Mapping):
        value = raw.get("login")
        return value if isinstance(value, str) and value else None
    return None


def _commit_user(raw: object) -> str | None:
    """The login behind a commit's `author` or `committer`, if GitHub linked one."""
    return _login(raw.get("user")) if isinstance(raw, Mapping) else None


#: What GitHub's `reviewDecision` values mean here. `REVIEW_REQUIRED` is absent
#: on purpose: it says a review is still owed, which is not a decision and gets
#: no badge. So is every value GitHub may add later.
_REVIEW_DECISIONS: Mapping[str, ReviewDecision] = {
    "APPROVED": ReviewDecision.APPROVED,
    "CHANGES_REQUESTED": ReviewDecision.CHANGES_REQUESTED,
}


def _review_decision(raw: object) -> ReviewDecision | None:
    """A pull request's current review decision, or None when there is none.

    An issue has no such field, and neither has a response from before it was
    asked for; both read as no decision.
    """
    return _REVIEW_DECISIONS.get(raw) if isinstance(raw, str) else None


def _is_app_account(raw: object) -> bool:
    """Whether an actor is one GitHub marks as an app, rather than a person.

    `Bot` is the only `__typename` that means it. A query written before the
    field was asked for returns an author without one, which reads as not a bot.
    """
    return isinstance(raw, Mapping) and raw.get("__typename") == "Bot"


# --- notifications -----------------------------------------------------------


def parse_subject_url(url: object) -> tuple[str, str, int, ItemType] | None:
    """Split a notification `subject.url` into owner, repo, number and type.

    `/repos/{owner}/{repo}/pulls/{number}` is a pull request;
    `/repos/{owner}/{repo}/issues/{number}` is an issue. The URL is never
    fetched — it is read for the reference it already contains.
    """
    if not isinstance(url, str):
        return None
    parts = [segment for segment in url.split("/") if segment]
    if len(parts) < 5:
        return None
    kind, number_text = parts[-2], parts[-1]
    if kind == "pulls":
        item_type = ItemType.PR
    elif kind == "issues":
        item_type = ItemType.ISSUE
    else:
        return None
    if not number_text.isdigit():
        return None
    try:
        repos_at = len(parts) - 1 - parts[::-1].index("repos")
    except ValueError:
        return None
    if repos_at + 2 >= len(parts):
        return None
    owner, repo = parts[repos_at + 1], parts[repos_at + 2]
    return owner, repo, int(number_text), item_type


@dataclass(frozen=True, slots=True)
class NotificationTrigger:
    """One notification, reduced to the item it names and why it arrived."""

    owner: str
    repo: str
    number: int
    item_type: ItemType
    reason: str
    thread_id: str
    updated_at: datetime

    @property
    def identity(self) -> ItemIdentity:
        return ItemIdentity.for_github(
            self.owner, self.repo, self.number, self.item_type
        )

    @property
    def is_team_mention(self) -> bool:
        return self.reason == "team_mention"

    @property
    def is_review_requested(self) -> bool:
        return self.reason == "review_requested"


def parse_notification(raw: Mapping[str, object]) -> NotificationTrigger | None:
    """One notification thread, or None when it names nothing this app tracks.

    Discussions, releases, check suites and bare commits are skipped: they are
    not items.
    """
    subject = raw.get("subject")
    if not isinstance(subject, Mapping):
        return None
    if subject.get("type") not in _TRACKED_SUBJECT_TYPES:
        return None
    reference = parse_subject_url(subject.get("url"))
    if reference is None:
        return None
    owner, repo, number, item_type = reference

    updated_at = parse_timestamp(raw.get("updated_at"))
    if updated_at is None:
        return None
    thread_id = raw.get("id")
    reason = raw.get("reason")
    return NotificationTrigger(
        owner=owner,
        repo=repo,
        number=number,
        item_type=item_type,
        reason=reason if isinstance(reason, str) else "",
        thread_id=str(thread_id) if thread_id is not None else "",
        updated_at=updated_at,
    )


@dataclass(frozen=True, slots=True)
class TeamMention:
    """A mention that reached me through a team.

    `MentionedEvent` does not fire for team mentions, so the notification is the
    only evidence there is, and the thread id and its `updated_at` are the only
    stable things on it. The key is both, so a later @team mention on a thread
    that already has one re-arms the reason instead of being read as a re-read
    of the first.

    That works because notifications are fetched with a `since` watermark: a
    thread nothing touched is not returned again, and one that is returned
    unchanged carries the same `updated_at` and so the same key. A new key needs
    the thread to have actually moved.

    The cost of that choice, accepted: `updated_at` moves for anything happening
    on the thread, not only for a mention, so a thread I was @team-mentioned on
    can re-arm the reason on activity that was not a fresh mention. Occasional
    and in the direction of showing me too much, which is the safe direction.
    """

    thread_id: str
    occurred_at: datetime

    @property
    def node_id(self) -> str:
        return f"team_mention:{self.thread_id}:{self.occurred_at.isoformat()}"


def team_mention_event(identity: ItemIdentity, mention: TeamMention) -> Event:
    return github_event(
        identity,
        EventKind.MENTIONED,
        mention.occurred_at,
        mention.node_id,
        payload={"via": "team", "thread_id": mention.thread_id},
    )


# --- item state --------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ItemSnapshot:
    """An issue or pull request as GraphQL last described it."""

    node_id: str
    owner: str
    repo: str
    number: int
    item_type: ItemType
    title: str | None
    url: str | None
    author: str | None
    created_at: datetime | None
    updated_at: datetime | None
    closed_at: datetime | None
    merged_at: datetime | None
    is_open: bool
    #: GitHub calls the author an app account. A bot that runs as a plain user
    #: account is indistinguishable here and is named in the configuration.
    author_is_bot: bool = False
    assignees: tuple[str, ...] = ()
    requested_users: tuple[str, ...] = ()
    requested_teams: tuple[str, ...] = ()
    #: GitHub's own summary of where the review stands. Always None for an
    #: issue, which has no such field.
    review_decision: ReviewDecision | None = None
    #: A pull request its author has not asked anyone to look at yet. Always
    #: False for an issue, which has no such field.
    is_draft: bool = False

    @property
    def identity(self) -> ItemIdentity:
        return ItemIdentity.for_github(
            self.owner, self.repo, self.number, self.item_type
        )

    def review_requested_of(self, viewer: str) -> bool:
        return any(_is_me(login, viewer) for login in self.requested_users)


def parse_item_node(node: Mapping[str, object] | None) -> ItemSnapshot | None:
    """An `Issue` or `PullRequest` node. None for anything else, including the
    nulls `nodes(ids:)` returns for ids that no longer resolve."""
    if not isinstance(node, Mapping):
        return None
    typename = node.get("__typename")
    if typename == "PullRequest":
        item_type = ItemType.PR
    elif typename == "Issue":
        item_type = ItemType.ISSUE
    else:
        return None

    node_id = node.get("id")
    number = node.get("number")
    repository = node.get("repository")
    if not isinstance(node_id, str) or not isinstance(number, int):
        return None
    if not isinstance(repository, Mapping):
        return None
    owner = _login(repository.get("owner"))
    name = repository.get("name")
    if owner is None or not isinstance(name, str):
        return None

    state = node.get("state")
    merged_at = parse_timestamp(node.get("mergedAt"))
    closed_at = parse_timestamp(node.get("closedAt"))
    is_open = state == "OPEN" if isinstance(state, str) else closed_at is None

    return ItemSnapshot(
        node_id=node_id,
        owner=owner,
        repo=name,
        number=number,
        item_type=item_type,
        title=node.get("title") if isinstance(node.get("title"), str) else None,
        url=node.get("url") if isinstance(node.get("url"), str) else None,
        author=_login(node.get("author")),
        created_at=parse_timestamp(node.get("createdAt")),
        updated_at=parse_timestamp(node.get("updatedAt")),
        closed_at=closed_at,
        merged_at=merged_at,
        is_open=is_open,
        author_is_bot=_is_app_account(node.get("author")),
        assignees=_connection_logins(node.get("assignees")),
        requested_users=_requested(node.get("reviewRequests"), "User"),
        requested_teams=_requested(node.get("reviewRequests"), "Team"),
        review_decision=_review_decision(node.get("reviewDecision")),
        # An issue has no such field, and neither has a response from before it
        # was asked for. Both read as not a draft.
        is_draft=node.get("isDraft") is True,
    )


def _connection_logins(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, Mapping):
        return ()
    nodes = raw.get("nodes")
    if not isinstance(nodes, Sequence):
        return ()
    out = [_login(entry) for entry in nodes if isinstance(entry, Mapping)]
    return tuple(login for login in out if login is not None)


def _requested(raw: object, typename: str) -> tuple[str, ...]:
    """Requested reviewers of one kind.

    `requestedReviewer` is null for bots, mannequins and teams the token cannot
    see, so every level is checked before it is read.
    """
    if not isinstance(raw, Mapping):
        return ()
    nodes = raw.get("nodes")
    if not isinstance(nodes, Sequence):
        return ()
    out: list[str] = []
    for entry in nodes:
        if not isinstance(entry, Mapping):
            continue
        reviewer = entry.get("requestedReviewer")
        if not isinstance(reviewer, Mapping):
            continue
        if reviewer.get("__typename") != typename:
            continue
        name = reviewer.get("login") if typename == "User" else reviewer.get(
            "combinedSlug"
        )
        if isinstance(name, str) and name:
            out.append(name)
    return tuple(out)


def events_from_snapshot(
    snapshot: ItemSnapshot, viewer: str, *, close_from_state: bool = True
) -> list[Event]:
    """State-derived events: creation, current metadata, and close or merge.

    The metadata event carries everything about the item that GitHub can change
    under it — title, url, type, open or not, draft or not, and the review
    decision. It keys off the item's `updatedAt`, so an unchanged item
    contributes nothing on the next refresh and one that moved contributes one
    new row.

    The close and merge here name no actor — the item's own fields do not say
    who did it — and they share the natural key of the timeline events that do.
    The first row under a key is the one that stays, so `close_from_state` is
    False when the read behind this snapshot stopped short of the close moment:
    the attributed event is still ahead of the next read, and an unattributed row
    now would take that key from it for good. See `refresh.record_item`.
    """
    identity = snapshot.identity
    events: list[Event] = []

    if snapshot.created_at is not None:
        events.append(
            github_event(
                identity,
                EventKind.ITEM_CREATED,
                snapshot.created_at,
                snapshot.node_id,
                actor=snapshot.author,
                by_me=_is_me(snapshot.author, viewer),
                payload={
                    "title": snapshot.title,
                    "url": snapshot.url,
                    "item_type": snapshot.item_type.value,
                    # What lets a bot's pull request enter at the bot level. An
                    # event written before this field existed simply carries no
                    # claim, and the item is not a bot's.
                    "author_is_bot": snapshot.author_is_bot,
                },
            )
        )

    metadata_at = snapshot.updated_at or snapshot.created_at
    if metadata_at is not None:
        events.append(
            github_event(
                identity,
                EventKind.ITEM_METADATA,
                metadata_at,
                f"{snapshot.node_id}:{_iso(metadata_at)}",
                payload={
                    "title": snapshot.title,
                    "url": snapshot.url,
                    "item_type": snapshot.item_type.value,
                    "is_open": snapshot.is_open,
                    "review_decision": (
                        snapshot.review_decision.value
                        if snapshot.review_decision is not None
                        else None
                    ),
                    "is_draft": snapshot.is_draft,
                },
            )
        )

    if not close_from_state:
        return events

    if snapshot.merged_at is not None:
        events.append(
            github_event(
                identity,
                EventKind.MERGED,
                snapshot.merged_at,
                f"{snapshot.node_id}:{_iso(snapshot.merged_at)}",
            )
        )
    elif snapshot.closed_at is not None:
        events.append(
            github_event(
                identity,
                EventKind.CLOSED,
                snapshot.closed_at,
                f"{snapshot.node_id}:{_iso(snapshot.closed_at)}",
            )
        )
    return events


# --- timeline ----------------------------------------------------------------


#: `payload["reviewer"]` spells a team with this prefix; anything else is a
#: user login. Consumers of `github.review_requested` and
#: `github.review_request_removed` read it back with `team_reviewer_slug`.
TEAM_REVIEWER_PREFIX = "team:"


def reviewer_name(typename: str | None, name: str | None) -> str | None:
    """The `payload["reviewer"]` value for one reviewer.

    A login as it stands, a team as `team:owner/slug`, and None when GitHub
    would not name the reviewer at all — which is how a team invisible to this
    token arrives.
    """
    if name is None:
        return None
    return f"{TEAM_REVIEWER_PREFIX}{name}" if typename == "Team" else name


def team_reviewer_slug(reviewer: object) -> str | None:
    """The team slug behind a `payload["reviewer"]`, or None for a user."""
    if isinstance(reviewer, str) and reviewer.startswith(TEAM_REVIEWER_PREFIX):
        return reviewer[len(TEAM_REVIEWER_PREFIX) :] or None
    return None


@dataclass(frozen=True, slots=True)
class _Reviewer:
    typename: str | None
    name: str | None


def _reviewer(raw: object) -> _Reviewer:
    if not isinstance(raw, Mapping):
        return _Reviewer(None, None)
    typename = raw.get("__typename")
    name = raw.get("login") if typename == "User" else raw.get("combinedSlug")
    return _Reviewer(
        typename if isinstance(typename, str) else None,
        name if isinstance(name, str) else None,
    )


def events_from_timeline(
    snapshot: ItemSnapshot,
    nodes: Iterable[Mapping[str, object]],
    viewer: str,
    *,
    review_request_attributed: bool = False,
    team_requests_seen: Iterable[str] = (),
    windowed: bool = False,
) -> list[Event]:
    """Translate one item's timeline items.

    `review_requested`, `assigned` and `mentioned` are emitted only when they
    target me: the evaluator does not filter, so anything emitted here becomes a
    reason the item is on my list.

    `windowed` says this item has been read before, so its unrecorded history
    starts at its own watermark. That is what decides when a commit happened.
    See `_pushed_at`.

    Team-routed review requests are the hard case, because the timeline never
    says which team is mine. `review_request_attributed` — something else in
    this refresh established that a review is requested of me here — is the only
    evidence available, and it is used narrowly:

    * A request naming a team falls back to it only when the timeline holds no
      request aimed at me by name. One that does explains the attribution on its
      own, and any team alongside it is somebody else's.
    * A *removal* never falls back to it. Attribution says a review is wanted
      from me; it says nothing about which team's request is being withdrawn, so
      believing it lets a foreign team's removal cancel my real one. A team
      removal is emitted only for a team whose request this tool already
      recorded — `team_requests_seen` for earlier refreshes, plus whatever this
      call emits as it goes.
    * A request GitHub would not name a reviewer for at all falls back to
      attribution only while the item's own state still shows a team request.
      A null reviewer is also how a bot, a mannequin and a deleted account
      present, and reading one of those as mine invents a reason and starts the
      waiting clock at the wrong moment.

    `payload["reviewer"]` carries the user login, or the team's slug prefixed
    `team:`, and is None when GitHub would not name the reviewer at all.
    """
    identity = snapshot.identity
    events: list[Event] = []
    entries = [node for node in nodes if isinstance(node, Mapping)]
    my_teams = {slug.lower() for slug in team_requests_seen}
    attributed = review_request_attributed and not _requests_me_by_name(
        entries, viewer
    )
    has_team_request = bool(snapshot.requested_teams)

    for node in entries:
        typename = node.get("__typename")
        node_id = node.get("id")
        node_id = node_id if isinstance(node_id, str) else None
        at = parse_timestamp(node.get("createdAt"))

        match typename:
            case "IssueComment":
                if node_id is None or at is None:
                    continue
                actor = _login(node.get("author"))
                events.append(
                    github_event(
                        identity,
                        EventKind.COMMENT,
                        at,
                        node_id,
                        actor=actor,
                        by_me=_is_me(actor, viewer),
                    )
                )

            case "PullRequestReview":
                submitted = parse_timestamp(node.get("submittedAt"))
                if node_id is None or submitted is None:
                    continue  # a pending review has not been submitted
                actor = _login(node.get("author"))
                state = node.get("state")
                events.append(
                    github_event(
                        identity,
                        EventKind.REVIEW,
                        submitted,
                        node_id,
                        actor=actor,
                        by_me=_is_me(actor, viewer),
                        payload={"state": state} if isinstance(state, str) else None,
                    )
                )

            case "PullRequestCommit":
                commit = node.get("commit")
                if node_id is None or not isinstance(commit, Mapping):
                    continue
                # `pushedDate` is dead, so the commit date is the best available
                # stand-in for when the push happened.
                committed = parse_timestamp(commit.get("committedDate"))
                if committed is None:
                    continue
                landed = _pushed_at(committed, snapshot, windowed=windowed)
                # Both sides are read because either can be the one GitHub
                # linked to an account: a rebase or a squash-merge keeps my
                # authorship while somebody else commits it, and a commit I
                # made under an email my account does not know resolves only
                # through the committer. A commit whose *both* addresses are
                # unlinked stays anonymous — nothing here can recover that.
                author = _commit_user(commit.get("author"))
                committer = _commit_user(commit.get("committer"))
                actor = author or committer
                events.append(
                    github_event(
                        identity,
                        EventKind.PUSHED,
                        landed,
                        node_id,
                        actor=actor,
                        by_me=_is_me(author, viewer) or _is_me(committer, viewer),
                        payload={"commit": commit.get("oid")},
                    )
                )

            case "HeadRefForcePushedEvent":
                if node_id is None or at is None:
                    continue
                actor = _login(node.get("actor"))
                events.append(
                    github_event(
                        identity,
                        EventKind.PUSHED,
                        at,
                        node_id,
                        actor=actor,
                        by_me=_is_me(actor, viewer),
                        payload={"force": True},
                    )
                )

            case "ReviewRequestedEvent" | "ReviewRequestRemovedEvent":
                if node_id is None or at is None:
                    continue
                reviewer = _reviewer(node.get("requestedReviewer"))
                removal = typename == "ReviewRequestRemovedEvent"
                if not _targets_me(
                    reviewer,
                    viewer,
                    attributed=attributed,
                    removal=removal,
                    my_teams=my_teams,
                    has_team_request=has_team_request,
                ):
                    continue
                if not removal and reviewer.typename == "Team" and reviewer.name:
                    my_teams.add(reviewer.name.lower())
                kind = (
                    EventKind.REVIEW_REQUEST_REMOVED
                    if removal
                    else EventKind.REVIEW_REQUESTED
                )
                actor = _login(node.get("actor"))
                events.append(
                    github_event(
                        identity,
                        kind,
                        at,
                        node_id,
                        actor=actor,
                        by_me=_is_me(actor, viewer),
                        payload={
                            "reviewer_type": reviewer.typename,
                            "reviewer": reviewer_name(reviewer.typename, reviewer.name),
                        },
                    )
                )

            case "AssignedEvent" | "UnassignedEvent":
                if node_id is None or at is None:
                    continue
                assignee = _login(node.get("assignee"))
                if not _is_me(assignee, viewer):
                    continue
                kind = (
                    EventKind.ASSIGNED
                    if typename == "AssignedEvent"
                    else EventKind.UNASSIGNED
                )
                actor = _login(node.get("actor"))
                events.append(
                    github_event(
                        identity,
                        kind,
                        at,
                        node_id,
                        actor=actor,
                        by_me=_is_me(actor, viewer),
                    )
                )

            case "MentionedEvent":
                # `actor` on a MentionedEvent is the person mentioned, not the
                # person who wrote the mention: matching it against the viewer
                # finds my mentions without parsing any comment bodies. Whoever
                # did the mentioning is not in the payload, so `actor` is left
                # unset rather than filled in with me.
                if node_id is None or at is None:
                    continue
                if not _is_me(_login(node.get("actor")), viewer):
                    continue
                events.append(
                    github_event(identity, EventKind.MENTIONED, at, node_id)
                )

            case "ClosedEvent" | "MergedEvent" | "ReopenedEvent":
                # Keyed on the item and the instant, not on the timeline node, so
                # this attributed close and the state-derived one for the same
                # close are one row.
                #
                # Residual, accepted: a close, a reopen and a second close inside
                # one second give the two closes one key, and the second is
                # dropped, so the item reads as reopened until something moves it
                # again. GitHub timestamps are whole seconds and the keys of rows
                # already written may not change, so nothing short of a new key
                # fixes it and a new key would split every close in the log from
                # its state-derived twin.
                if at is None:
                    continue
                kind = {
                    "ClosedEvent": EventKind.CLOSED,
                    "MergedEvent": EventKind.MERGED,
                    "ReopenedEvent": EventKind.REOPENED,
                }[typename]
                actor = _login(node.get("actor"))
                events.append(
                    github_event(
                        identity,
                        kind,
                        at,
                        f"{snapshot.node_id}:{_iso(at)}",
                        actor=actor,
                        by_me=_is_me(actor, viewer),
                    )
                )

    return events


def _pushed_at(
    committed: datetime, snapshot: ItemSnapshot, *, windowed: bool
) -> datetime:
    """When a commit landed on the item, as closely as GitHub will say.

    `committedDate` is where GitHub files a commit in the timeline, not when it
    was pushed: `pushedDate` is dead, and a commit made on Monday and pushed on
    Friday sits at Monday. Recording that is what lets a push land *before* a
    done I pressed on Wednesday, so the item never comes back — the trigger is
    lost silently and no later refresh recovers it.

    A first read has nothing better to offer and every commit is genuinely old,
    so the commit date stands. A later read is different: everything before the
    item's own watermark is already in the log, so a commit this read is seeing
    for the first time landed after that watermark, and the item's `updatedAt` is
    the one timestamp in the response that cannot be earlier than that. The
    commit date is kept when it is later still, which is only clock skew.
    Over-dating a stale commit shows the item too early rather than not at all,
    which is the safe direction; a commit already in the log keeps the date it
    was first recorded with, because its natural key is unchanged and the append
    is dropped.

    That holds however far back the read reached. A batch shares one `since` and
    can be sent further back than this item needs, but the extra stretch is
    stretch already recorded, so the only commits this decides for are the new
    ones — which is why `windowed` is the item's own history and not the batch's.
    """
    if not windowed or snapshot.updated_at is None:
        return committed
    return max(committed, snapshot.updated_at)


def _targets_me(
    reviewer: _Reviewer,
    viewer: str,
    *,
    attributed: bool,
    removal: bool,
    my_teams: set[str],
    has_team_request: bool,
) -> bool:
    """Whether a review request or its removal is one aimed at me.

    A `User` reviewer is decided outright, in both directions. A `Team` reviewer
    — or a null one, which is what a reviewer this token cannot read looks like
    — cannot be resolved from the timeline, so the two directions part company:
    a request may fall back to attribution, a removal may only match a team this
    tool has already recorded a request for. A null reviewer needs the item's own
    state to still show a team request before attribution can speak for it. See
    `events_from_timeline`.
    """
    if reviewer.typename == "User":
        return _is_me(reviewer.name, viewer)
    if removal:
        return reviewer.name is not None and reviewer.name.lower() in my_teams
    if reviewer.typename is None:
        return attributed and has_team_request
    return attributed


def unattributed_team_request(
    nodes: Iterable[Mapping[str, object]],
    events: Iterable[Event],
    *,
    has_team_request: bool = True,
) -> datetime | None:
    """When the oldest unemitted team-routed review request in this window came.

    A request naming a team is emitted only when something else established that
    a review is wanted from me here. Without that evidence the window holds a
    request this tool cannot yet call mine, and moving the item's timeline
    watermark past it would put it beyond every later refresh — the one refresh
    with notifications and search behind it included. Answering *when* is what
    lets the watermark stop short of it instead.

    `has_team_request` is whether the item's own state still shows a team
    request, and it gates the null reviewers for the same reason
    `events_from_timeline` gates them: a request for a bot or a departed account
    is never going to become mine, and waiting for it would hold the watermark
    still for good.

    None when every team-routed request in the window was emitted, which
    includes a window that held none.
    """
    emitted = {
        event.natural_key
        for event in events
        if event.kind is EventKind.REVIEW_REQUESTED
    }
    oldest: datetime | None = None
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        if node.get("__typename") != "ReviewRequestedEvent":
            continue
        reviewer = _reviewer(node.get("requestedReviewer"))
        if reviewer.typename == "User":
            continue
        if reviewer.typename is None and not has_team_request:
            continue
        node_id = node.get("id")
        at = parse_timestamp(node.get("createdAt"))
        if not isinstance(node_id, str) or at is None:
            continue
        if github_natural_key(EventKind.REVIEW_REQUESTED, node_id) in emitted:
            continue
        if oldest is None or at < oldest:
            oldest = at
    return oldest


def timeline_moment(node: Mapping[str, object]) -> datetime | None:
    """One entry's own place in the timeline.

    The coordinate system `timelineItems(since:)` filters on: `createdAt` for an
    event, the commit date for a commit. Also the order the connection returns
    entries in, which is what lets two reads of the same window be folded back
    into one.
    """
    commit = node.get("commit")
    at = parse_timestamp(node.get("createdAt"))
    if at is None and isinstance(commit, Mapping):
        at = parse_timestamp(commit.get("committedDate"))
    return at


def newest_timeline_moment(
    nodes: Iterable[Mapping[str, object]],
) -> datetime | None:
    """The latest instant any entry in this window carries.

    That is what makes it a resume point — a walk that gave up part way has read
    everything up to here, and asking for this instant again is what the next
    refresh does with it.

    None for a window that held nothing.
    """
    newest: datetime | None = None
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        at = timeline_moment(node)
        if at is not None and (newest is None or at > newest):
            newest = at
    return newest


def _requests_me_by_name(
    entries: Sequence[Mapping[str, object]], viewer: str
) -> bool:
    """Whether the timeline holds a review request naming me, not a team."""
    for node in entries:
        if node.get("__typename") != "ReviewRequestedEvent":
            continue
        reviewer = _reviewer(node.get("requestedReviewer"))
        if reviewer.typename == "User" and _is_me(reviewer.name, viewer):
            return True
    return False


def dedupe(events: Iterable[Event]) -> list[Event]:
    """Drop repeats of a natural key, keeping the first.

    Order matters at the call site: timeline-derived close and merge events come
    first so the version that knows who did it survives, and the state-derived
    fallback fills in only when the timeline window did not reach back that far.
    """
    seen: set[str] = set()
    out: list[Event] = []
    for event in events:
        if event.natural_key in seen:
            continue
        seen.add(event.natural_key)
        out.append(event)
    return out
