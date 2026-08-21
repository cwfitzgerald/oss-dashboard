from __future__ import annotations

from datetime import datetime, timezone

import fake_github as fake

from oss_dashboard.events import EventKind, ItemType
from oss_dashboard.github.translate import (
    TeamMention,
    dedupe,
    events_from_snapshot,
    events_from_timeline,
    parse_item_node,
    parse_notification,
    parse_subject_url,
    parse_timestamp,
    team_mention_event,
)

VIEWER = fake.VIEWER


def snapshot(**kwargs):
    parsed = parse_item_node(fake.pull_request(**kwargs))
    assert parsed is not None
    return parsed


def kinds(events):
    return [event.kind for event in events]


# --- notifications -----------------------------------------------------------


def test_subject_url_discriminates_pulls_from_issues() -> None:
    assert parse_subject_url(
        "https://api.github.com/repos/gfx-rs/wgpu/pulls/2345"
    ) == ("gfx-rs", "wgpu", 2345, ItemType.PR)
    assert parse_subject_url(
        "https://api.github.com/repos/gfx-rs/wgpu/issues/7"
    ) == ("gfx-rs", "wgpu", 7, ItemType.ISSUE)


def test_subject_url_rejects_anything_that_is_not_an_item() -> None:
    assert parse_subject_url("https://api.github.com/repos/o/r/releases/9") is None
    assert parse_subject_url("https://api.github.com/repos/o/r/pulls/nope") is None
    assert parse_subject_url(None) is None


def test_notification_names_its_item() -> None:
    parsed = parse_notification(
        fake.notification(reason="mention", owner="gfx-rs", name="wgpu", number=12)
    )
    assert parsed is not None
    assert parsed.identity.item_id == "gh:gfx-rs/wgpu#12"
    assert parsed.item_type is ItemType.PR
    assert parsed.reason == "mention"


def test_notifications_for_things_that_are_not_items_are_skipped() -> None:
    for subject_type in ("Discussion", "Release", "CheckSuite", "Commit"):
        raw = fake.notification(subject_type=subject_type)
        raw["subject"]["url"] = "https://api.github.com/repos/o/r/releases/1"
        assert parse_notification(raw) is None


def test_team_mention_becomes_a_mentioned_event() -> None:
    parsed = parse_notification(fake.notification(reason="team_mention", thread_id="99"))
    assert parsed is not None and parsed.is_team_mention
    event = team_mention_event(
        parsed.identity, TeamMention(parsed.thread_id, parsed.updated_at)
    )
    assert event.kind is EventKind.MENTIONED
    assert event.occurred_at == parsed.updated_at
    assert event.payload["via"] == "team"


def test_team_mention_key_re_arms_when_the_thread_moves() -> None:
    """The key is the thread and its `updated_at`. A thread read again unchanged
    keys the same and records nothing; one that moved keys anew, so a later
    @team mention arms the reason again."""
    first = TeamMention("99", parse_timestamp("2026-03-01T12:00:00Z"))
    same = TeamMention("99", parse_timestamp("2026-03-01T12:00:00Z"))
    later = TeamMention("99", parse_timestamp("2026-03-02T12:00:00Z"))
    other_thread = TeamMention("100", parse_timestamp("2026-03-01T12:00:00Z"))
    assert first.node_id == same.node_id
    assert first.node_id != later.node_id
    assert first.node_id != other_thread.node_id


# --- item state --------------------------------------------------------------


def test_timestamps_are_utc_aware() -> None:
    moment = parse_timestamp("2026-03-01T12:00:00Z")
    assert moment == datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
    assert moment.tzinfo is not None
    assert parse_timestamp(None) is None
    assert parse_timestamp("not a time") is None


def test_null_requested_reviewer_is_survivable() -> None:
    node = fake.pull_request()
    node["reviewRequests"]["nodes"].append({"requestedReviewer": None})
    parsed = parse_item_node(node)
    assert parsed is not None
    assert parsed.requested_users == ()


def test_snapshot_events_carry_github_timestamps() -> None:
    events = events_from_snapshot(
        snapshot(author=VIEWER, created_at="2026-02-01T09:00:00Z"), VIEWER
    )
    created = next(e for e in events if e.kind is EventKind.ITEM_CREATED)
    assert created.occurred_at == parse_timestamp("2026-02-01T09:00:00Z")
    assert created.by_me is True


def test_an_app_account_author_is_recorded_on_the_creation_event() -> None:
    """`Bot` is GitHub's own marking, and the creation event is where the
    projection reads it from — it never asks GitHub a second time."""
    parsed = parse_item_node(fake.pull_request(author="dependabot", author_type="Bot"))
    assert parsed is not None
    assert parsed.author_is_bot is True

    created = next(
        e
        for e in events_from_snapshot(parsed, VIEWER)
        if e.kind is EventKind.ITEM_CREATED
    )
    assert created.payload["author_is_bot"] is True
    assert created.actor == "dependabot"


def test_an_ordinary_author_is_not_a_bot() -> None:
    parsed = parse_item_node(fake.pull_request(author="alice"))
    assert parsed is not None
    assert parsed.author_is_bot is False
    created = next(
        e
        for e in events_from_snapshot(parsed, VIEWER)
        if e.kind is EventKind.ITEM_CREATED
    )
    assert created.payload["author_is_bot"] is False


def test_an_author_with_no_typename_is_not_a_bot() -> None:
    """What a response from before the field was asked for looks like."""
    node = fake.pull_request(author="alice")
    node["author"] = {"login": "alice"}
    parsed = parse_item_node(node)
    assert parsed is not None
    assert parsed.author_is_bot is False


def test_a_merged_item_records_its_merge() -> None:
    events = events_from_snapshot(
        snapshot(
            state="MERGED",
            merged_at="2026-03-05T10:00:00Z",
            closed_at="2026-03-05T10:00:00Z",
        ),
        VIEWER,
    )
    assert EventKind.MERGED in kinds(events)
    assert EventKind.CLOSED not in kinds(events)


def test_a_withheld_close_leaves_the_rest_of_the_snapshot_alone() -> None:
    """The close is the only thing `close_from_state` governs. Creation and
    metadata are not in doubt and are recorded either way."""
    state = snapshot(
        state="MERGED",
        merged_at="2026-03-05T10:00:00Z",
        closed_at="2026-03-05T10:00:00Z",
    )
    withheld = events_from_snapshot(state, VIEWER, close_from_state=False)
    assert EventKind.MERGED not in kinds(withheld)
    assert EventKind.CLOSED not in kinds(withheld)
    assert kinds(withheld) == [
        kind for kind in kinds(events_from_snapshot(state, VIEWER))
        if kind is not EventKind.MERGED
    ]


def test_metadata_key_moves_only_when_the_item_does() -> None:
    unchanged = events_from_snapshot(snapshot(), VIEWER)
    again = events_from_snapshot(snapshot(), VIEWER)
    changed = events_from_snapshot(
        snapshot(title="renamed", updated_at="2026-03-04T12:00:00Z"), VIEWER
    )
    key = lambda events: [  # noqa: E731
        e.natural_key for e in events if e.kind is EventKind.ITEM_METADATA
    ]
    assert key(unchanged) == key(again)
    assert key(unchanged) != key(changed)


# --- timeline ----------------------------------------------------------------


def test_comments_reviews_and_pushes_translate_with_by_me() -> None:
    events = events_from_timeline(
        snapshot(),
        [
            fake.comment("IC_1", author=VIEWER),
            fake.comment("IC_2", author="someone"),
            fake.review("PRR_1", author=VIEWER),
            fake.pushed("PRC_1", author="someone"),
        ],
        VIEWER,
    )
    assert kinds(events) == [
        EventKind.COMMENT,
        EventKind.COMMENT,
        EventKind.REVIEW,
        EventKind.PUSHED,
    ]
    assert [e.by_me for e in events] == [True, False, True, False]


def test_a_pending_review_is_not_a_review() -> None:
    events = events_from_timeline(
        snapshot(), [fake.review("PRR_1", submitted=None, state="PENDING")], VIEWER
    )
    assert events == []


def test_a_commit_with_no_github_user_still_records_a_push() -> None:
    events = events_from_timeline(snapshot(), [fake.pushed(author=None)], VIEWER)
    assert kinds(events) == [EventKind.PUSHED]
    assert events[0].actor is None and events[0].by_me is False


def test_a_push_is_mine_when_only_the_committer_resolves_to_me() -> None:
    """An unlinked author email is the common case for my own commits; the
    committer is the other half of the same question."""
    events = events_from_timeline(
        snapshot(), [fake.pushed(author=None, committer=VIEWER)], VIEWER
    )
    assert kinds(events) == [EventKind.PUSHED]
    assert events[0].by_me is True
    assert events[0].actor == VIEWER


def test_a_push_is_mine_when_i_authored_what_someone_else_committed() -> None:
    events = events_from_timeline(
        snapshot(), [fake.pushed(author=VIEWER, committer="someone")], VIEWER
    )
    assert events[0].by_me is True
    assert events[0].actor == VIEWER


def test_someone_elses_push_stays_someone_elses() -> None:
    events = events_from_timeline(
        snapshot(), [fake.pushed(author="someone", committer="another")], VIEWER
    )
    assert events[0].by_me is False
    assert events[0].actor == "someone"


def test_only_assignments_to_me_are_recorded() -> None:
    events = events_from_timeline(
        snapshot(),
        [
            fake.assigned("AE_1", assignee="someone-else"),
            fake.assigned("AE_2", assignee=VIEWER),
            fake.assigned("AE_3", assignee=VIEWER, removed=True),
        ],
        VIEWER,
    )
    assert kinds(events) == [EventKind.ASSIGNED, EventKind.UNASSIGNED]


def test_only_mentions_of_me_are_recorded() -> None:
    events = events_from_timeline(
        snapshot(),
        [fake.mentioned("ME_1", who="someone-else"), fake.mentioned("ME_2", who=VIEWER)],
        VIEWER,
    )
    assert kinds(events) == [EventKind.MENTIONED]
    assert events[0].natural_key.endswith("ME_2")


def test_a_review_request_for_someone_else_is_not_mine() -> None:
    events = events_from_timeline(
        snapshot(), [fake.review_requested(user="someone-else")], VIEWER
    )
    assert events == []


def test_a_direct_review_request_needs_no_corroboration() -> None:
    events = events_from_timeline(
        snapshot(), [fake.review_requested(user=VIEWER)], VIEWER
    )
    assert kinds(events) == [EventKind.REVIEW_REQUESTED]


def test_a_team_review_request_counts_only_when_attributed() -> None:
    timeline = [fake.review_requested(team="gfx-rs/reviewers")]
    assert events_from_timeline(snapshot(), timeline, VIEWER) == []
    attributed = events_from_timeline(
        snapshot(), timeline, VIEWER, review_request_attributed=True
    )
    assert kinds(attributed) == [EventKind.REVIEW_REQUESTED]
    assert attributed[0].payload["reviewer_type"] == "Team"


def test_a_foreign_teams_request_is_not_mine_when_i_was_asked_by_name() -> None:
    """Attribution says a review is wanted from me. A request naming me
    explains that on its own, so the team alongside it is somebody else's."""
    events = events_from_timeline(
        snapshot(),
        [
            fake.review_requested("RRE_1", user=VIEWER, at="2026-03-01T08:00:00Z"),
            fake.review_requested(
                "RRE_2", team="gfx-rs/wgpu-core", at="2026-03-01T09:00:00Z"
            ),
        ],
        VIEWER,
        review_request_attributed=True,
    )
    assert kinds(events) == [EventKind.REVIEW_REQUESTED]
    assert events[0].payload["reviewer"] == VIEWER


def test_a_foreign_teams_removal_cannot_cancel_my_own_request() -> None:
    events = events_from_timeline(
        snapshot(),
        [
            fake.review_requested("RRE_1", user=VIEWER, at="2026-03-01T08:00:00Z"),
            fake.review_requested(
                "RRE_2", team="gfx-rs/wgpu-core", at="2026-03-01T09:00:00Z"
            ),
            fake.review_requested(
                "RRE_3",
                team="gfx-rs/wgpu-core",
                at="2026-03-01T10:00:00Z",
                removed=True,
            ),
        ],
        VIEWER,
        review_request_attributed=True,
    )
    assert kinds(events) == [EventKind.REVIEW_REQUESTED]
    assert [e.payload["reviewer"] for e in events] == [VIEWER]


def test_a_team_removal_lands_only_for_a_team_we_recorded_a_request_from() -> None:
    events = events_from_timeline(
        snapshot(),
        [
            fake.review_requested(
                "RRE_1", team="gfx-rs/wgpu-core", at="2026-03-01T08:00:00Z"
            ),
            fake.review_requested(
                "RRE_2", team="gfx-rs/naga", at="2026-03-01T09:00:00Z"
            ),
            fake.review_requested(
                "RRE_3",
                team="gfx-rs/wgpu-core",
                at="2026-03-01T10:00:00Z",
                removed=True,
            ),
        ],
        VIEWER,
        review_request_attributed=True,
    )
    assert kinds(events) == [
        EventKind.REVIEW_REQUESTED,
        EventKind.REVIEW_REQUESTED,
        EventKind.REVIEW_REQUEST_REMOVED,
    ]
    assert [e.payload["reviewer"] for e in events] == [
        "team:gfx-rs/wgpu-core",
        "team:gfx-rs/naga",
        "team:gfx-rs/wgpu-core",
    ]


def test_a_team_removal_believes_a_request_from_an_earlier_refresh() -> None:
    """The request it withdraws may be several refreshes back, so what the log
    already holds counts as well as what is in this window."""
    removal = [
        fake.review_requested("RRE_9", team="gfx-rs/wgpu-core", removed=True)
    ]
    assert (
        events_from_timeline(
            snapshot(), removal, VIEWER, review_request_attributed=True
        )
        == []
    )
    remembered = events_from_timeline(
        snapshot(),
        removal,
        VIEWER,
        review_request_attributed=True,
        team_requests_seen={"gfx-rs/wgpu-core"},
    )
    assert kinds(remembered) == [EventKind.REVIEW_REQUEST_REMOVED]
    assert remembered[0].payload["reviewer"] == "team:gfx-rs/wgpu-core"


def test_a_removal_naming_me_needs_nothing_else() -> None:
    events = events_from_timeline(
        snapshot(), [fake.review_requested(user=VIEWER, removed=True)], VIEWER
    )
    assert kinds(events) == [EventKind.REVIEW_REQUEST_REMOVED]
    assert events[0].payload["reviewer"] == VIEWER


def test_a_removal_with_no_named_reviewer_is_never_mine() -> None:
    """A team this token cannot see arrives as a null reviewer. Believing it
    would let any repository's unrelated removal drop my pending request."""
    assert (
        events_from_timeline(
            snapshot(),
            [fake.review_requested(removed=True)],
            VIEWER,
            review_request_attributed=True,
            team_requests_seen={"gfx-rs/wgpu-core"},
        )
        == []
    )


def test_a_null_reviewer_is_a_team_only_while_the_item_says_so() -> None:
    """A null reviewer is how a team this token cannot see arrives — and equally
    how a bot, a mannequin and a deleted account arrive. Attribution says a
    review is wanted from me somewhere on this item; only the item's own state
    saying a team was asked makes this the request it is talking about."""
    timeline = [fake.review_requested()]
    assert events_from_timeline(snapshot(), timeline, VIEWER) == []
    assert (
        events_from_timeline(
            snapshot(), timeline, VIEWER, review_request_attributed=True
        )
        == []
    )
    assert kinds(
        events_from_timeline(
            snapshot(requested_teams=("gfx-rs/wgpu-core",)),
            timeline,
            VIEWER,
            review_request_attributed=True,
        )
    ) == [EventKind.REVIEW_REQUESTED]


def test_a_request_for_a_bot_is_never_mine() -> None:
    """The item's state names no team, so the null reviewer is somebody else's
    and inventing a reason for it would start the waiting clock at their
    request."""
    events = events_from_timeline(
        snapshot(requested_users=(VIEWER,)),
        [
            fake.review_requested("RRE_1", user=VIEWER, at="2026-03-01T10:00:00Z"),
            fake.review_requested("RRE_2", at="2026-03-03T10:00:00Z"),
        ],
        VIEWER,
        review_request_attributed=True,
    )
    assert [event.natural_key for event in events] == [
        "github.review_requested:RRE_1"
    ]


def test_close_keys_off_the_item_so_both_views_of_it_agree() -> None:
    state = snapshot(state="CLOSED", closed_at="2026-03-02T10:00:00Z")
    from_timeline = events_from_timeline(
        state, [fake.closed(actor="someone", at="2026-03-02T10:00:00Z")], VIEWER
    )
    from_state = events_from_snapshot(state, VIEWER)
    merged = dedupe(from_timeline + from_state)
    closes = [e for e in merged if e.kind is EventKind.CLOSED]
    assert len(closes) == 1
    assert closes[0].actor == "someone"  # the timeline knows who; the state does not
