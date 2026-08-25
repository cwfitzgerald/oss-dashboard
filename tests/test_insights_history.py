"""The wait history panel: how the acts are grouped, and how it is spelled."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta

from conftest import at
from test_insights_engine import AUTHOR, snap, tev, trace

from oss_dashboard.config import DEFAULT_INSIGHTS_TIERS
from oss_dashboard.insights.engine import PhaseKind
from oss_dashboard.insights.history import wait_history
from oss_dashboard.insights.models import EventKind, PrSnapshot, PrState, TimelineEvent
from oss_dashboard.web import display


def history(
    pr: PrSnapshot,
    events: Sequence[TimelineEvent],
    *,
    now: datetime | None = None,
    permissions: Mapping[str, str] | None = None,
):
    return wait_history(
        pr,
        trace(pr, events),
        permissions or {},
        now if now is not None else at(days=30),
    )


def review(when: datetime, actor: str = "rev") -> TimelineEvent:
    """A review that hands the pull request back to its author.

    A review by anyone but the author is a reviewer action under every rule the
    page offers, so the side moves whatever the permissions say.
    """
    return tev(EventKind.REVIEW, when, actor=actor, review_state="COMMENTED")


def phrases(read) -> list[tuple[str, str, str]]:
    """Every row, newest state last, as (state, person, sentence)."""
    return [
        (block.kind.value, row.actor, row.phrase)
        for block in read.blocks
        for row in block.rows
    ]


# -- the three-way split ------------------------------------------------------


def test_a_person_working_through_a_state_change_gets_a_row_on_each_side() -> None:
    """The act that moved the side is the first act of the state it opened, so a
    row never spans two phases and its sentence never mixes two waits."""
    events = [
        review(at(days=1)),
        review(at(days=1, hours=1)),
        tev(EventKind.PUSH, at(days=1, hours=2), actor=AUTHOR),
        review(at(days=1, hours=3)),
    ]

    read = history(snap(), events)

    assert phrases(read) == [
        ("reviewer", AUTHOR, "filed it"),
        ("author", "rev", "commented 2 times"),
        ("reviewer", AUTHOR, "pushed"),
        ("author", "rev", "commented"),
    ]


def test_two_people_in_one_state_get_one_row_each() -> None:
    """A row never holds more than one person: the panel answers who waited on
    whom, and a shared row would name nobody."""
    events = [
        tev(EventKind.PUSH, at(days=1), actor=AUTHOR),
        tev(EventKind.PUSH, at(days=1, hours=1), actor="helper", association="MEMBER"),
        tev(EventKind.PUSH, at(days=1, hours=2), actor=AUTHOR),
    ]

    read = history(snap(), events)

    assert phrases(read) == [
        ("reviewer", AUTHOR, "filed it and pushed 2 times"),
        ("reviewer", "helper", "pushed"),
    ]


def test_a_day_of_silence_starts_a_new_row() -> None:
    """A sitting is a stretch of work, not a whole state: two bursts a month
    apart read as two visits and not as one long one."""
    events = [
        tev(EventKind.PUSH, at(days=1), actor=AUTHOR),
        tev(EventKind.PUSH, at(days=1, hours=23), actor=AUTHOR),
        tev(EventKind.PUSH, at(days=4), actor=AUTHOR),
    ]

    read = history(snap(), events)

    assert phrases(read) == [
        ("reviewer", AUTHOR, "filed it and pushed 2 times"),
        ("reviewer", AUTHOR, "pushed"),
    ]


def test_a_gap_of_exactly_a_day_holds_the_row_together() -> None:
    """The threshold is a whole day's silence, and a day is not yet a day's
    silence."""
    events = [
        tev(EventKind.PUSH, at(days=2), actor=AUTHOR),
        tev(EventKind.PUSH, at(days=3), actor=AUTHOR),
        tev(EventKind.PUSH, at(days=4, seconds=1), actor=AUTHOR),
    ]

    read = history(snap(), events)

    assert phrases(read) == [
        ("reviewer", AUTHOR, "filed it"),
        ("reviewer", AUTHOR, "pushed 2 times"),
        ("reviewer", AUTHOR, "pushed"),
    ]


def test_the_gap_is_measured_from_the_last_act_not_the_first() -> None:
    """A sitting can run as long as the work does: an unbroken stream of pushes
    is one visit however long it lasts."""
    events = [
        tev(EventKind.PUSH, at(days=1 + step * 0.5), actor=AUTHOR)
        for step in range(10)
    ]

    read = history(snap(), events)

    assert phrases(read) == [("reviewer", AUTHOR, "filed it and pushed 10 times")]


def test_an_assignment_change_reaches_no_row() -> None:
    """Assignment moves no side, so it explains no wait and is left out of the
    panel and out of its counts."""
    events = [
        tev(EventKind.ASSIGNED, at(days=1), actor="rev", subject="rev"),
        tev(EventKind.UNASSIGNED, at(days=2), actor="rev", subject="rev"),
    ]

    read = history(snap(), events)

    assert phrases(read) == [("reviewer", AUTHOR, "filed it")]


# -- the phrase ---------------------------------------------------------------


def test_a_row_names_each_kind_of_act_once_and_counts_it() -> None:
    """Ordered by when each kind last happened, so the sentence ends on what the
    person did last."""
    events = [
        tev(EventKind.READY, at(hours=1), actor=AUTHOR),
        tev(EventKind.PUSH, at(hours=2), actor=AUTHOR),
        tev(EventKind.COMMENT, at(hours=3), actor=AUTHOR),
        tev(EventKind.PUSH, at(hours=4), actor=AUTHOR),
    ]

    read = history(snap(), events)

    assert read.blocks[-1].rows[0].phrase == (
        "marked ready, commented, and pushed 2 times"
    )


def test_a_line_comment_and_a_bare_review_both_read_as_commenting() -> None:
    """One act named twice would read as two different things; the itemised list
    still names each as it happened."""
    events = [
        review(at(days=1)),
        tev(EventKind.THREAD_COMMENT, at(days=1, hours=1), actor="rev"),
        tev(EventKind.COMMENT, at(days=1, hours=2), actor="rev"),
    ]

    read = history(snap(), events)

    row = read.blocks[1].rows[0]
    assert row.phrase == "commented 3 times"
    assert [act.label for act in row.acts] == [
        "left a review comment",
        "commented on a line",
        "commented",
    ]


def test_two_kinds_read_as_a_pair_and_three_take_the_comma() -> None:
    events = [
        tev(EventKind.PUSH, at(hours=1), actor=AUTHOR),
        tev(EventKind.COMMENT, at(hours=2), actor=AUTHOR),
    ]

    assert history(snap(), events).blocks[0].rows[0].phrase == (
        "filed it, pushed, and commented"
    )
    assert history(snap(), events[:1]).blocks[0].rows[0].phrase == "filed it and pushed"


def test_a_review_is_named_by_the_state_it_carries() -> None:
    events = [
        tev(EventKind.REVIEW, at(hours=1), actor="rev", review_state="APPROVED"),
        tev(
            EventKind.REVIEW,
            at(hours=2),
            actor="rev",
            review_state="CHANGES_REQUESTED",
        ),
    ]

    read = history(snap(), events, permissions={"rev": "write"})

    assert [
        act.label for block in read.blocks for row in block.rows for act in row.acts
    ] == ["filed it", "approved", "requested changes"]


# -- the phases ---------------------------------------------------------------


def test_consecutive_intervals_on_one_side_are_one_block() -> None:
    """An approval restarts a reviewer clock without changing the side, so the
    panel shows one block and its length is the whole stretch."""
    events = [tev(EventKind.REVIEW, at(days=2), actor="rev", review_state="APPROVED")]

    read = history(snap(), events, permissions={"rev": "write"}, now=at(days=10))

    assert [block.kind for block in read.blocks] == [PhaseKind.REVIEWER]
    assert read.blocks[0].elapsed == timedelta(days=10)
    assert read.reviewer == timedelta(days=10)


def test_the_three_totals_add_up_to_the_age_of_an_open_pull_request() -> None:
    events = [
        tev(EventKind.READY, at(days=1), actor=AUTHOR),
        tev(EventKind.COMMENT, at(days=3), actor="rev"),
        tev(EventKind.PUSH, at(days=6), actor=AUTHOR),
    ]

    read = history(snap(), events, now=at(days=30))

    assert read.reviewer + read.author + read.draft == read.age


def test_the_state_that_has_not_ended_is_the_one_that_is_running() -> None:
    read = history(snap(), [review(at(days=2))], now=at(days=9))

    assert [block.running for block in read.blocks] == [False, True]
    assert read.blocks[-1].elapsed == timedelta(days=7)


def test_a_merged_pull_request_ends_in_a_block_with_no_length() -> None:
    """The closed stretch a pull request ends in is over, so the bar stops at
    the close. The block stays, because it holds the merge."""
    pr = snap(state=PrState.MERGED, merged_at=at(days=4), closed_at=at(days=4))
    events = [tev(EventKind.MERGED, at(days=4), actor="rev")]

    read = history(pr, events, now=at(days=30))

    last = read.blocks[-1]
    assert last.kind is PhaseKind.CLOSED
    assert last.merged
    assert last.elapsed is None
    assert not last.running
    assert read.end == at(days=4)
    assert [act.label for row in last.rows for act in row.acts] == ["merged it"]


def test_a_closed_stretch_a_reopen_ended_is_a_state_with_a_length() -> None:
    """Time under a reopened pull request is time the pull request had."""
    events = [
        tev(EventKind.CLOSED, at(days=2), actor="rev"),
        tev(EventKind.REOPENED, at(days=5), actor=AUTHOR),
    ]

    read = history(snap(), events, now=at(days=9))

    closed = read.blocks[1]
    assert closed.kind is PhaseKind.CLOSED
    assert not closed.merged
    assert closed.elapsed == timedelta(days=3)
    assert read.end is None


# -- who a name belongs to ----------------------------------------------------


def test_a_person_wears_one_colour_across_the_whole_panel() -> None:
    """An act GitHub gave no association must not read differently from the next
    act by the same hand."""
    pr = snap(author_association="NONE")
    events = [
        tev(EventKind.PUSH, at(days=1), actor=AUTHOR, association=""),
        tev(EventKind.COMMENT, at(days=2), actor="rev", association="MEMBER"),
        tev(EventKind.PUSH, at(days=3), actor=AUTHOR, association="NONE"),
    ]

    read = history(pr, events)

    seen = {
        (row.actor, row.author, row.write)
        for block in read.blocks
        for row in block.rows
    }
    assert seen == {(AUTHOR, True, False), ("rev", False, True)}


def test_the_permission_cache_outranks_the_association() -> None:
    events = [tev(EventKind.COMMENT, at(days=1), actor="rev", association="NONE")]

    rows = history(snap(), events, permissions={"rev": "maintain"}).blocks[0].rows

    assert [(row.actor, row.write) for row in rows] == [(AUTHOR, False), ("rev", True)]


# -- the held date ------------------------------------------------------------


def stamps(read) -> list[tuple[str, str, str, str]]:
    """Every row's stamp, oldest first, as the four cells hold it."""
    panel = display.history_panel(read, at(days=30))
    return [
        (row.stamp.year, row.stamp.month, row.stamp.day, row.stamp.time)
        for block in reversed(panel.blocks)
        for row in reversed(block.rows)
    ]


def test_a_date_is_printed_once_and_held_by_the_rows_above_it() -> None:
    """The rows are already in strict order, so a repeated date says nothing."""
    events = [
        review(at(days=1)),
        tev(EventKind.PUSH, at(days=1, hours=4), actor=AUTHOR),
        review(at(days=1, hours=6)),
    ]

    read = history(snap(), events)

    assert stamps(read) == [
        ("", "Mar", "1", "12:00"),
        ("", "Mar", "2", "12:00"),
        ("", "", "", "16:00"),
        # The newest row is the one the panel is read from, so it dates itself.
        ("", "Mar", "2", "18:00"),
    ]


def test_the_year_appears_where_the_year_changes() -> None:
    """A bare Dec 11 does not say which December, and this data spans years."""
    pr = snap(created_at=at(days=-70))
    events = [tev(EventKind.PUSH, at(days=1), actor=AUTHOR)]

    read = history(pr, events)

    assert stamps(read) == [
        ("2025", "Dec", "21", "12:00"),
        # The newest row names a year only when it is not the current one, and
        # `now` is in 2026.
        ("", "Mar", "2", "12:00"),
    ]


def test_a_history_inside_one_year_prints_no_year_at_all() -> None:
    read = history(snap(), [review(at(days=1))])

    assert [stamp[0] for stamp in stamps(read)] == ["", ""]


def test_the_newest_row_always_dates_itself() -> None:
    """The panel is read from the top, so the row at the top has to say when it
    is without the row below it."""
    events = [tev(EventKind.COMMENT, at(hours=4), actor="rev")]

    read = history(snap(), events)

    # Both rows fall on Mar 1, and the newest phases it anyway.
    assert stamps(read) == [
        ("", "Mar", "1", "12:00"),
        ("", "Mar", "1", "16:00"),
    ]


def test_the_newest_row_names_its_year_when_it_is_not_the_current_one() -> None:
    read = history(
        snap(created_at=at(days=-400)),
        [],
        now=at(days=-300),
    )

    assert stamps(read) == [("2025", "Jan", "25", "12:00")]


def test_an_itemised_list_starts_holding_the_year_the_row_above_it_stated() -> None:
    """A sitting breaks on a day's silence, not on a year, so one can run from
    an evening into the next January and its list has to say so."""
    pr = snap(created_at=datetime.fromisoformat("2026-12-31T23:10:00+00:00"))
    events = [
        tev(
            EventKind.PUSH,
            datetime.fromisoformat("2026-12-31T23:50:00+00:00"),
            actor=AUTHOR,
        ),
        tev(
            EventKind.COMMENT,
            datetime.fromisoformat("2027-01-01T02:05:00+00:00"),
            actor=AUTHOR,
        ),
    ]

    now = datetime.fromisoformat("2027-02-01T00:00:00+00:00")
    read = history(pr, events, now=now)
    row = display.history_panel(read, now).blocks[0].rows[0]

    assert row.count == 3
    # The list runs newest first, and only the act that crossed the year names
    # one: the row above the list already said 2026.
    assert [(act.stamp.year, act.stamp.month, act.stamp.day) for act in row.acts] == [
        ("2027", "Jan", "1"),
        ("", "", ""),
        ("", "Dec", "31"),
    ]


def test_every_stamp_carries_its_whole_value_as_a_tooltip() -> None:
    """A held date leaves a bare time, which still has to say which day it was."""
    events = [
        tev(EventKind.COMMENT, at(hours=4), actor="rev"),
        tev(EventKind.PUSH, at(days=2), actor=AUTHOR),
    ]

    panel = display.history_panel(history(snap(), events), at(days=30))
    held = panel.blocks[0].rows[1]

    # The filing already said Mar 1, so this row shows a bare time.
    assert (held.actor, held.stamp.month, held.stamp.time) == ("rev", "", "16:00")
    assert held.stamp.full == "Mar 1, 2026, 16:00"


# -- the bar ------------------------------------------------------------------


def test_the_bar_is_linear_in_real_time_and_pairs_with_the_blocks() -> None:
    """Pointing at a interval lifts its block, so the two must be one list read
    from opposite ends."""
    events = [review(at(days=1)), tev(EventKind.PUSH, at(days=4), actor=AUTHOR)]

    panel = display.history_panel(history(snap(), events, now=at(days=5)), at(days=5))

    assert [block.index for block in panel.bar] == [0, 1, 2]
    assert [block.index for block in panel.blocks] == [2, 1, 0]
    assert [round(block.share) for block in panel.bar] == [20, 60, 20]
    assert panel.axis == ("Mar 1, 2026", "Mar 4, 2026", "now")


def test_the_legend_names_only_the_states_the_bar_drew() -> None:
    read = history(snap(), [tev(EventKind.PUSH, at(days=1), actor=AUTHOR)])


    assert display.history_panel(read, at(days=30)).legend == ("reviewer",)


def test_a_reviewer_length_is_coloured_and_the_others_are_not() -> None:
    """A long author wait or a long draft is not the project's neglect, which is
    the same reason the list does not colour them."""
    pr = snap(created_at=at(days=-1))
    events = [
        tev(EventKind.DRAFT, at(), actor=AUTHOR),
        tev(EventKind.READY, at(days=25), actor=AUTHOR),
        review(at(days=50)),
    ]

    panel = display.history_panel(
        history(pr, events, now=at(days=60)), at(days=60), DEFAULT_INSIGHTS_TIERS
    )

    top = display.wait_style(timedelta(days=21), DEFAULT_INSIGHTS_TIERS)

    # Newest first: the author wait that runs now, the 25d reviewer wait before
    # it, the 25d draft, and the day before the draft began.
    assert [(block.kind, block.length, block.style) for block in panel.blocks] == [
        ("author", "10d", ""),
        ("reviewer", "25d", top),
        ("draft", "25d", ""),
        ("reviewer", "1d", ""),
    ]


def test_the_headline_dashes_a_side_that_never_waited() -> None:
    """No time at all is not `<1m`."""
    assert display.total_days(timedelta()) == "—"
    assert display.total_days(timedelta(seconds=30)) == "<1m"


# -- the closed phase ----------------------------------------------------------


def test_a_reopen_puts_a_closed_phase_inside_the_life() -> None:
    """Time under a closed pull request is time the pull request had, so the
    panel draws it. It is the one case where the three totals do not reach the
    age, and the closed phase is the difference."""
    events = [
        tev(EventKind.CLOSED, at(days=5), actor=AUTHOR),
        tev(EventKind.REOPENED, at(days=15), actor=AUTHOR),
    ]

    read = history(snap(), events, now=at(days=40))

    assert [(block.kind.value, block.elapsed) for block in read.blocks] == [
        ("reviewer", timedelta(days=5)),
        ("closed", timedelta(days=10)),
        ("reviewer", timedelta(days=25)),
    ]
    assert read.age == timedelta(days=40)
    assert read.reviewer + read.author + read.draft == read.age - timedelta(days=10)


def test_the_phase_a_pull_request_ends_closed_in_has_no_length() -> None:
    """It is not over, so there is nothing to time, and the bar stops there."""
    events = [tev(EventKind.MERGED, at(days=5), actor=AUTHOR)]
    pr = snap(state=PrState.MERGED, merged_at=at(days=5), closed_at=at(days=5))

    read = history(pr, events, now=at(days=40))

    assert [(block.kind.value, block.elapsed) for block in read.blocks] == [
        ("reviewer", timedelta(days=5)),
        ("closed", None),
    ]
    assert not read.blocks[-1].running
    assert read.end == at(days=5)


def test_a_finished_pull_request_stops_when_it_finished() -> None:
    """Its age is the life the bar draws. A merge two years ago is not a
    two-year-old pull request, and an age that kept running would not match the
    totals beside it."""
    events = [tev(EventKind.MERGED, at(days=5), actor=AUTHOR)]
    pr = snap(state=PrState.MERGED, merged_at=at(days=5), closed_at=at(days=5))

    read = history(pr, events, now=at(days=400))

    assert read.age == timedelta(days=5)
    assert read.reviewer + read.author + read.draft == read.age


def test_an_open_pull_request_ages_to_now() -> None:
    read = history(snap(), [], now=at(days=40))

    assert read.age == timedelta(days=40)
    assert read.reviewer + read.author + read.draft == read.age


def test_an_approval_leaves_one_running_phase_longer_than_the_clock() -> None:
    """Consecutive intervals on one side are one phase, and an approval restarts
    the clock without changing the side. So the block spans both intervals and
    the clock the list showed spans only the last: the panel must not claim they
    are the same number."""
    events = [
        tev(
            EventKind.REVIEW,
            at(days=10),
            actor="maint",
            association="MEMBER",
            review_state="APPROVED",
        )
    ]
    pr = snap()
    read = wait_history(
        pr, trace(pr, events), {"maint": "write"}, at(days=40)
    )

    assert [(block.kind.value, block.elapsed) for block in read.blocks] == [
        ("reviewer", timedelta(days=40))
    ]
    assert read.blocks[0].running
