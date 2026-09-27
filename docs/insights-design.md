# Repository Insights

The Insights page monitors the health of one project at a time, over everyone's pull requests, not just what involves me. It answers two questions: who is each open PR waiting on and for how long, and whether review responsiveness is getting better or worse over the project's life.

This is a separate subsystem. It lives in the same application, shares the chrome, the token path, the SQLite file, and the top bar's rate-limit reading — a fact about the token that either subsystem may record — and shares nothing else. It never reads or writes the dashboard's event log, it derives no item state, and the dashboard behaves identically whether Insights was ever opened. The reference mockup is `design/insights-mockup.html`; the header, bound, and range controls follow `design/insights-top-ui-mockup.html`.

## The page

Linked from the top bar between Dashboard and Log. At the top is a free-text repository box accepting any `owner/name`, with suggestions from the configured repositories and from repositories already in the insights store, one flat list; the dashboard's external one-offs and TODOs are not suggested. Selecting a repository shows its current data immediately from the local store, fetching nothing. A repository with nothing stored shows an empty page; Refresh repository and Import are the two ways to fill it.

On the header's right sit the last-refreshed line and, to its right, the **Refresh repository** button — the only thing on this page that contacts GitHub. It is a split button: the face names the fetch bound and presses the walk; the caret picks the bound (see Fetching). Right-aligned on the line below sit **Import** and **Export** (see Import and export). The response-rule toggle (see Waiting) leads that same line, because it reframes everything below it. Then the filter bar and the PR list — the list is the working surface and leads the page — and below the list, the synthesis: a stat line and the wait graph.

Durations on this page display in days — 23d, never 3w2d — in hours under one day, in minutes under one hour, and `<1m` below that. One unit, so every number on the page compares at a glance. Dates that name a week carry the year — `Jun 15, 2025` — everywhere one appears; the data spans years, and a bare `Jun 15` does not say which.

## Waiting

Every open pull request is at any moment **waiting for** exactly one side: the **author** (the author owes the next move) or the **reviewer** (the project owes it). Which side a PR is waiting for, and for how long, is the page's headline number.

The timeline events that matter are formal reviews (approve, request changes, comment-review), PR comments, review-thread comments, pushes, draft transitions, close, merge, reopen, and assignment changes. An assignment change is not a reviewer action or an author response. It records who was an assignee at each moment. Events with one timestamp use this order: unassignment, assignment, draft, ready, reopen, review, comment, push, then close or merge. Identifiers never set the order. Within reviews and comments, the author's events occur after other events. For reviews by the same side, approval occurs before comment-review, and a request for changes occurs last. Other ties do not change the result.

A **reviewer action** puts the PR back on the author. A per-page **response rule** toggle selects one of three options. Switching it recomputes locally and fetches nothing:

- **Assignees** (default) — a formal review by anyone but the author, or a comment by someone who was an assignee at the time of the comment and is not the author.
- **Write access** — a formal review or comment by a non-author with write access.
- **Reviews only** — a formal review by a non-author with write access.

An **author response** puts it back on the reviewer: a push by anyone, or a comment or review reply by the author. Any push counts — a maintainer pushing to the branch does not discharge the review obligation; even if we push, we still need to approve.

The clock: a PR starts waiting for a reviewer when it is filed non-draft, when it leaves draft, or when it is reopened as non-draft. The clock runs from that moment. A reviewer action hands it to the author with a fresh clock. The author's first response after that hands it back to the reviewer. The reviewer wait runs from that first response. Later author activity does not advance or reset it. Thus, a PR reviewed four weeks ago, pushed three weeks ago, and pushed again one week ago has waited for a reviewer for three weeks.

**Approval is the exception**: an approval by someone with write access leaves the PR waiting for the reviewer from the approval time. The approved PR is waiting for a maintainer to merge it. Such a PR has an approved badge. A later push keeps the side, clock, and badge. A later reviewer action applies the normal side and clock rules. Only a request for changes by someone with write access removes the badge. Close and merge do not remove it. An approval by someone without write access, or with unknown access, gives no badge. If the response rule counts that review, it is an ordinary reviewer action. Otherwise, it changes nothing.

Draft time waits for no one and runs no clock.

A close or a merge ends the current interval. Nothing is lost by it: every completed reviewer-wait interval is kept, so a closed PR still reports its total time waiting for a reviewer, and history keeps feeding the graph.

## Excluded authors

Some pull requests are machinery, not work: a merge queue opens a draft PR to test each merge and closes it within the hour. A configured list of excluded authors removes these PRs from the page. A PR whose author login matches an entry, ignoring case, derives nothing: it is not in the list, the counts, the snapshots, the stat block, the graph, or the weekly table, and no search or filter finds it. The page does not count or mention excluded PRs. The store still holds them, because the store is a cache of GitHub. Export carries them, and a change to the list recomputes locally and fetches nothing. The list excludes PRs by their author only. An excluded author's reviews and comments on other PRs count as the response rule says. The shipped list is `mergify`.

## The graph

One chart shows how long PRs wait for a reviewer. It shows a weekly distribution from the earliest stored PR to now. A week starts at Monday 00:00 UTC. A week counts each PR that was ready and waiting for a reviewer at any time in the week. Each PR contributes the longest wait that it reached in that week. A PR that still waits at the sample time contributes its wait at that time. The sample time is the end of the week, or now for the current week. Percentiles use linear interpolation between adjacent ranked values. A vendored uPlot draws the chart. It uses one static file, no build step, and no CDN.

The percentiles are selectable: p25, p50, p90, p95, p99, and p100, each a chip that toggles its line, all on by default. The last lit chip will not toggle off. A toggle rewrites the URL in place and adds no history entry. Each percentile keeps one fixed color from a magma ramp — deep purple at p25 rising to hot orange at p100, so the tail burns hottest. Each theme samples the window of the ramp that clears its surface; both windows are validated for monotone lightness, step separation, and contrast, and the exact values are in the mockup. Percentile lines can never cross, so vertical order identifies them as well. Direct labels sit at the line ends, one axis in days, and the scale re-fits whatever is visible. The y-axis defaults to linear; a toggle switches it to an asinh scale — linear near zero, logarithmic above — so day-scale and year-scale waits can share one readable axis when the tail is long. The choice is encoded in the URL like every filter.

A range selector above the chart limits the visible window: the last 1, 3, 6, or 12 months, the year to date, and all time (the default) — plus a custom window set by dragging across the chart, which zooms to the selection, or typed exactly into a from/to pair of date inputs the Custom chip opens beside itself, overlaying what sits to its right rather than growing the chart; drag and inputs write the same window. The selection is encoded in the URL like every filter, changing it updates the chart and the list in place without moving the page, and both axes re-fit the visible window. A month step from a day the target month lacks lands on its last day.

Closed PRs contribute to every week they were open and waiting, which is what keeps the history honest: a mass-close does not erase past neglect.

The chart is interactive: a tooltip follows the pointer showing the week, every visible percentile, and how many PRs were waiting for a reviewer. A dashed vertical line marks the **comparison week** — the baseline the stat block's deltas compare against, four weeks ago by default. Hovering the graph previews the hovered week as the baseline, and the deltas follow live. Clicking a week sets it as the comparison week and swaps the list to that week's snapshot at once, in place; a **Back to now** button undoes it. One quiet line under the chart says what it draws. The same data is available as a plain table for accessibility, and the chart's label and the table's caption name the drawn window.

## The list

Default view: ready PRs, sorted by longest current wait; a sort axis offers newest and oldest instead. Each row is the two-line shape the dashboard uses. Line one is the title. A small copy button follows the title and puts the PR's github.com URL on the clipboard. Line two reads the way GitHub's PR list does — `#N opened 24d ago by author`, with the author's avatar beside the name — plus a short note of why it waits where it does. On the right: the approved badge when it applies, the assignee as avatar plus name (`unassigned` in the danger color when there is none — a PR nobody shepherds should pop), a one-word waiting-for pill (`reviewer` / `author`), and the wait clock.

Author and assignee names are colored by write access: green with write access, yellow without, muted when unknown. Avatars come from GitHub's CDN at render time and are not stored.

A closed or merged row keeps its history visible: its clock shows the total time it spent waiting for a reviewer over its life, and it carries no waiting-for pill. Draft rows use the draft pull-request Octicon in the muted color, the way GitHub draws them.

Filters follow the dashboard's grammar — dropdown selectors, axes AND, values within an axis OR, encoded in the URL, defaults on a bare URL. Waiting for is the exception: it picks exactly one value.

- **State** — ready (default) / draft / closed / merged / all.
- **Waiting for** — exactly one of reviewer / author / any. Defaults to reviewer while State sits on ready alone, so a bare URL opens on what the project owes; any other State choice defaults it to any, because closed and merged PRs wait on nobody. A choice written in the URL always stands.
- **Approved** — only PRs wearing the badge.
- **Waiting longer than** — the insights tier thresholds configured in Settings, or a length I type; reads the current wait, which closed and merged rows do not have.
- **Author** — has write access / does not.
- **Assignee** — a specific user / unassigned / any; the dropdown offers whoever is assigned now, in snapshots too.
- **Search** — substring, not fuzzy, over title, author login, assignee logins, and number.

The list header has clickable counts for ready, waiting for reviewer, approved, and drafts. Each count applies its filter. The count for the current view is bold. A snapshot header shows one plain count of rows that match the current filters. The chart's line-end labels show each visible percentile at the last drawn week (`p95 25d`). Between the list and graph, a two-row stat block shows bold numbers without boxes. The first row shows ready and draft counts, the reviewer-wait count and its share of ready PRs, and the approved-but-unmerged count with the oldest wait. The second row shows all six current percentiles and their change from the comparison week (`p50 4d (−1d)`). Each value has its chart color. The row starts with the named baseline (`vs week of Jul 20, 2025 · 4w ago`). That label links to the week's snapshot. The snapshot includes each PR that was open at any time in that week, including PRs that are now closed. Each row shows its longest wait in the week. Its pill names the side for that wait. When a waiting-for filter is active, the row shows that side's longest wait. A PR that still waited at the sample time shows its wait at that time. State, assignees, and badge read as of the week's end. The filters apply to snapshots. Wide screens show the block as two rows. Below approximately 1,100px, the block becomes two columns. Each span has a fixed width and tabular numerals. Number changes do not move or wrap the layout.

## The wait history panel

The wait clock is a control. Pressing it opens the wait history of that PR as a modal over the list. A row whose clock is a dash opens the same panel: a draft owes nobody, so there is no number to explain, which is exactly when the question is worth asking. Nothing else on the row opens it — the title still goes to GitHub and the copy button still copies. The panel derives everything from the stored timeline and contacts GitHub for nothing.

The panel opens with the PR's number and title, then when it was opened, its age, its author, its assignees, and its state. This part mirrors the row it came from and colors names the way the list does, by write access. A panel opened from a snapshot row names the week that row belongs to. Below that is one line in the words the list uses — waiting for reviewer, the clock, and since when. That line always reads the current wait, so a panel opened from a snapshot row does not repeat the clock on that row: the row's clock is the longest wait inside its week, and the panel is the whole life. The named week says why the two differ. After that line come the whole time this PR spent waiting for a reviewer, waiting for its author, and in draft, and its age. The age of an open PR runs to now; the age of a closed or merged PR stops at the close. The three totals add up to the age, unless the PR was closed and reopened, which puts closed time inside its life.

Under that is a bar of the PR's whole life, linear in real time: one segment per phase, in the phase's color, newest on the right. A 134-day draft dominates its bar, and it should. The bar carries a legend and dates its two ends and its middle.

The rest of the panel is one block per phase, newest first. A phase is one side, one draft, or one closed stretch, however many people moved inside it and however long apart: consecutive intervals on one side are one phase, so an approval that restarts a reviewer clock does not start a new one. A PR that was closed and reopened carries a closed phase between the two, because time under a closed PR is time the PR had. The closed stretch a finished PR ends in is not drawn as one: it is not over, it has no length, and the bar stops at the close.

A block names its phase and how long that phase ran. The length comes first and the name after it, in two columns, once for the whole block, level with the middle of its rows — merged, the way a spreadsheet merges a cell. The phase's color is a rail down the left edge of the block, the same color the bar uses for that segment. A reviewer length is colored by the same thresholds the list uses for a clock. No other length is colored, for the same reason the list leaves those plain. The phase that has not ended carries the word `running` under its name. Every length in a block is that block's own, so the reviewer lengths add up to the reviewer total in the panel's headline. A running reviewer phase can be longer than the clock the list showed, because an approval restarts that clock inside one phase.

Beside the block's cell are its rows, newest first. A row is one group of changes: one person, one sitting. The events are split three times, in this order — by the phase each event ends in, then by whose hand it was, then by a day's silence. A day's silence is a gap longer than a day; a gap of exactly a day is not one. So the act that moved the side is the first act of the phase it opened, never the last act of the phase it closed, and a person who works through a phase change gets a row on each side of it. A row never holds more than one person.

A row says its person's acts as one phrase: each kind of act named once and counted, ordered by when each kind last happened — `marked ready, commented, and pushed 2 times`. Inside the blocks a name carries a third color: the PR's author reads purple, and everyone else reads by write access as elsewhere. The row divider stops at the block's cell, and the row is text: the only control on it is the count.

A row that covers more than one act says how many, on the line below its sentence. That count opens the whole list, itemized — every event on its own line with its own time, newest at the top, nothing combined. While it is open the row gives up its own timestamp, because the events carry the times.

Assignment events are left out of the panel and out of its counts. They move no side.

Pointing at a bar segment lifts its block, and pointing at a block lifts its segment. The lift is subtle.

Rows are already in strict order, so a timestamp is not carrying the sequence: it only says roughly when. A timestamp is four columns of fixed width — year, month, day, time — so each part lands in the same place on every row of the panel, itemized lists included. A date is printed on the oldest row that has it and held by the newer rows above it, which is the direction the panel is read in. The year is held the same way and appears where the year changes. Each itemized list is its own column of times and holds its own dates, starting from the year the row above it already stated. Every timestamp carries its full value as a tooltip, the held ones included, so a bare time still says which day it was.

## Fetching

Pressing Refresh repository fetches each PR that changed after the repository cursor. GraphQL returns PRs in newest-updated order. The walk stops after it passes the cursor. The app then fetches and stores each new or changed timeline. The caret selects a bound: 3 months, 1 year, 5 years, or all time. The button shows the bound, and the app remembers it for each repository. The first refresh backfills each PR within the bound. A wider bound deepens the next backfill. A narrower bound does not remove stored data. The quiet line under the chart shows where stored history starts when the bound limits it.

A press stops when the rate limit reaches the configured floor, which is 1,000 by default. The live-run panel receives the pages walked, PR count, and rate-limit state over SSE. The app stores a resume cursor. The next press continues from it. A complete timeline for an unchanged PR is not fetched again. Thus, a list page that needs more than one press completes across presses.

If GitHub does not return a complete timeline, the app marks that PR unreadable and continues. The page derives nothing from that PR and shows the number skipped. Each later press retries it until a complete timeline arrives. The same rule applies when a snapshot arrives but its timeline does not. The page stays interactive, and rows update as results arrive.

A press is not recorded on the Log page; the Log stays the dashboard's durable record. Insights keeps its own per-repository record instead: the last-refreshed time and the resume cursor.

The app stores `authorAssociation` with each PR, review, and comment. Owner, member, and collaborator mean write access. Every other returned association, including `NONE`, means no write access. A missing association is unknown. When the token has push access, a targeted collaborator-permission query refines the assignee result. The app replaces this cache on each refresh, including when no assignees remain. When the token lacks push access, or its cache is empty, the page warns that colors use `authorAssociation` only and are approximate.

Single-user data (avatars, permission lookups) aside, nothing here contacts GitHub outside the button press: no fetch on page load, on repository selection, on rule toggle, or on a timer.

## Import and export

Export writes the selected repository's slice of the insights store — PR snapshots, timelines, the fetch cursor, the last-refreshed time, and the permission cache — to one zstandard-compressed binary file, so one person's backfill can spare another the walk. The file opens with a magic number and a version slug; import rejects a file whose magic or version does not match exactly, and the format promises nothing across versions. Import accepts a file for any repository, configured or not, and replaces that repository's stored data wholesale — safe, because the store is a rebuildable cache and GitHub stays its source of truth. The permission cache travels so a recipient whose token could not build one still gets exact write-access colours. Neither button contacts GitHub.

## Storage

Insights owns its own tables in the same SQLite file: per-repository PR snapshots, their timeline events, the fetch cursors, and the permission cache. This store is a **rebuildable cache of GitHub**, and GitHub is its source of truth — unlike the event log, which is the record of my actions and observations and can never be reconstructed. A refetch may therefore correct or replace what is stored, and dropping an insights table loses nothing that a backfill cannot restore. Waiting states, clocks, percentiles, and the stat block are all derived from the stored timeline at read time; no derived number is stored as truth, which is what makes the response-rule toggle a pure recompute.

## Definitions

- **waiting for** = which side owes the next move on a PR: the author or the reviewer
- **ready** = open and not draft
- **reviewer action** = an event that puts a PR back on the author; its definition is the response rule
- **author response** = a push by anyone (a push never discharges the review obligation), or a comment or review reply by the author; puts the PR back on the reviewer
- **reviewer wait clock** = how long a PR has been waiting for a reviewer; the first author response after a reviewer action starts it, later author activity never moves it
- **response rule** = the active frame of the reviewer-action toggle
- **comparison week** = the baseline of the stat block's deltas; four weeks ago by default, moved by clicking the graph
- **backfill** = the first fetch of a repository's PRs, reaching as far as the bound admits; resumable across presses
- **phase** = one unbroken stretch on one side, one unbroken draft, or one unbroken closed stretch; a run of consecutive intervals on the same side is one phase. Not the **State** filter, which is a filter axis over ready / draft / closed / merged
- **group of changes** = one person's acts in one phase with no day's silence in them; one row of the wait history panel
- **insights store** = the subsystem's own tables; a rebuildable cache of GitHub, not a record

## Invariants

These hold everywhere and outrank any section above that appears to say otherwise. The main design document's invariants continue to govern the dashboard; these govern Insights.

- Insights never writes to GitHub.
- GitHub is contacted only by the Refresh repository button I pressed. Never on page load, on selection, on a toggle, on a timer, or in the background.
- Insights never reads or writes the dashboard's event log, and no dashboard state, clock, or reason ever derives from insights data.
- The insights store is a rebuildable cache; GitHub is its source of truth. Every waiting state, clock, and statistic is derived from the stored timeline, never stored as truth.
- Repeating a refresh changes no stored GitHub data unless GitHub changed. Refresh metadata can change.
