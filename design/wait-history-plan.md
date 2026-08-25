# Wait history panel — what has to change

Spec: `docs/insights-design.md`, **The wait history panel**. Approved and
written. Reference rendering: `design/wait-history-mockup.html`.

Nothing here is decided by the code. Where the code and the document disagree,
the document wins.

## Engine

`insights/engine.py`. The panel needs the ordered timeline cut into segments,
each knowing which event opened it and which events fell inside it. `_run`
already walks exactly those boundaries and throws the pairing away.

- New `SegmentKind` (`REVIEWER` / `AUTHOR` / `DRAFT`). `Side` cannot carry it:
  draft is not a side.
- New `TraceSegment(kind, start, end, events)`, frozen and slotted like its
  neighbours, `events` a tuple of `TimelineEvent` with the opener first.
- `_run` collects segments alongside the spans it already appends, and
  `PrTrace` grows `segments: tuple[TraceSegment, ...]`.

`_run` is the load-bearing function and the change must be provably inert. A
test should assert, per fixture, that the segments partition the timeline with
no gaps or overlaps, that each segment's opener is the event at its start, and
that summing segment durations by kind reproduces `waits`, `author_waits` and
`draft_spans` exactly. Existing `_run` assertions must not move.

Assignment events are outside the panel, so `ASSIGNED` and `UNASSIGNED` do not
enter a segment's `events`.

## Grouping

New `insights/history.py`, pure, no clock but a passed `now` for the running
segment.

- `HistoryRow(actor, events, phrase)` and `HistoryBlock(kind, start, end,
  elapsed, rows)`.
- The three-way split: by segment, then by actor, then on a gap over 24h.
  Groups within a segment sort by their first event.
- The phrase: map each event to a verb (`thread_comment` and a review with no
  state both read `commented`), name each verb once with a count, order the
  verbs by when each *last* happened, join with `and` / Oxford comma.

## Display

`web/display.py`.

- `days_text` grows two units: minutes under an hour, `<1m` below that. Its
  docstring carries a contract — *"Must match the chart script's `fmtDays`: same
  arithmetic, same double"* — so `fmtDays` in the chart script grows the same two
  units in the same commit, and a test pins the pair together at the boundaries
  (59s, 60s, 3599s, 3600s). The document's duration rule was widened to match.
- The tier for a segment's own length, reusing `INSIGHTS_WARN` /
  `INSIGHTS_BAD`, coloured for `REVIEWER` only.
- The held-date stamp. Better in Python than in a template: the memory of what
  the row below printed has to be explicit, and it runs oldest-first while the
  template renders newest-first. Emits four cells per row plus the tooltip.

## Web

- `GET /insights/history` (`repo`, `number`, and the snapshot week when the
  press came from a snapshot row) returning
  `partials/insights_history_modal.html`. Reads the stored snapshot and timeline
  through `InsightsStore`, runs the trace, builds the blocks. Contacts nothing.
  `NO_STORE_HEADERS`, and 404 on an unknown PR, like `item_history`.
- `insights_row.html`: the `.wclock` span becomes a button carrying
  `data-action="wait-history"` and the PR's repo and number.
- `insights_snapshot_row.html`: the same, plus the week, which the panel names
  because a snapshot clock is the longest wait inside that week and not a
  current wait.
- `static/app.js`: one more case in the existing `data-action` switch calling
  `openModal`. The modal machinery, the dismiss path and the focus handling all
  already exist and need no change.
- CSS: the panel's rules from the mockup. The rail, the merged cell, the row
  grid, the four-column stamp, the count control, the bar.

## Colours

Two rules in one panel, which is deliberate.

- The top of the panel mirrors the row it came from, so the author reads by
  write access there, as the list does.
- Inside the blocks the PR's author reads purple and everyone else reads by
  write access.

## Tests

- `tests/test_insights_engine.py` — the segment partition properties above.
- New `tests/test_insights_history.py` — the split at a state change, the split
  at a change of hand, the split at a day's silence, the verb ordering (the
  Jun 12 case: `marked ready, commented, and pushed 2 times`), one person per
  row, and the held-date sequence including the year boundary and a sitting that
  crosses one.
- `tests/test_web_insights.py` — the route renders for an open, a draft, a
  closed and a merged PR, and for a snapshot row with its week named; 404 on an
  unknown number; the clock is a button; and no HTTP call is attempted.
- Wherever `days_text` is asserted today, the two new units at their
  boundaries.

## Not in scope

The bar-to-block pairing is hover only, so the narrow sheet has none. Making
blocks focusable would give it to the keyboard too, and that is a separate
decision.
