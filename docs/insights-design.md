# Repository Insights

The Insights page monitors the health of one project at a time, over everyone's pull requests, not just what involves me. It answers two questions: who is each open PR waiting on and for how long, and whether review responsiveness is getting better or worse over the project's life.

This is a separate subsystem. It lives in the same application, shares the chrome, the token path, the SQLite file, and the top bar's rate-limit reading — a fact about the token that either subsystem may record — and shares nothing else. It never reads or writes the dashboard's event log, it derives no item state, and the dashboard behaves identically whether Insights was ever opened. The reference mockup is `design/insights-mockup.html`.

## The page

Linked from the top bar between Dashboard and Log. At the top is a dropdown of the configured repositories — the same table Settings owns, exclusive and shared alike; external one-offs and TODOs do not appear. Selecting a repository shows its current data immediately from the local store, fetching nothing.

Beside the dropdown is a **Refresh repository** button, the only thing on this page that contacts GitHub. The response-rule toggle (see Waiting) sits with the repository controls, because it reframes everything below it. Then the filter bar and the PR list — the list is the working surface and leads the page — and below the list, the synthesis: a stat line and the wait graph.

Durations on this page display in days — 23d, never 3w2d — and in hours under one day. One unit, so every number on the page compares at a glance.

## Waiting

Every open pull request is at any moment **waiting for** exactly one side: the **author** (the author owes the next move) or the **reviewer** (the project owes it). Which side a PR is waiting for, and for how long, is the page's headline number.

The timeline events that matter: formal reviews (approve, request changes, comment-review), PR comments, review-thread comments, pushes, draft transitions, close, merge, reopen, and assignment changes. An assignment change is never a reviewer action and never an author response; it only records who was an assignee at each moment. Events that share a timestamp order by kind — state and assignment changes, then reviews, then comments, then pushes, then close and merge — never by identifier, so a same-second review and push leave the PR waiting for the reviewer. Within a kind, the author's events order after everyone else's, so a same-second exchange ends with the author having answered; events still tied after that sit on one side, and their order changes nothing.

A **reviewer action** puts the PR back on the author. What qualifies is a per-page toggle — the **response rule** — with three frames, because I do not yet know which one reflects reality; switching recomputes locally and fetches nothing:

- **Assignees** (default) — a formal review by anyone but the author, or a comment by someone who was an assignee at the time of the comment and is not the author.
- **Write access** — a formal review or comment by a non-author with write access.
- **Reviews only** — a formal review by a non-author with write access.

An **author response** puts it back on the reviewer: a push by anyone, or a comment or review reply by the author. Any push counts — a maintainer pushing to the branch does not discharge the review obligation; even if we push, we still need to approve.

The clock: a PR starts waiting for a reviewer when it is filed non-draft, when it leaves draft, or when it is reopened — the clock runs from that moment. A reviewer action hands it to the author with a fresh clock. The author's first response after that hands it back to the reviewer, and the reviewer wait runs from that first response; later author activity does not advance or reset it. So a PR reviewed four weeks ago, pushed three weeks ago, and pushed again one week ago has been waiting for a reviewer for three weeks.

**Approval is the exception**: a review whose state is approve, by someone with write access, leaves the PR waiting for the reviewer, clock from the approval — an approved PR is waiting on a maintainer to merge it, and that neglect must be visible. Such a PR wears an approved badge. A later push leaves it waiting for the reviewer with its clock intact; a later reviewer action applies the normal rules to the side and the clock, but the badge stands: only a write-access review that requests changes, or the PR closing or merging, removes it. An approval by someone without write access — or whose access is unknown — confers no badge: where the rule counts their review, it is an ordinary reviewer action; where it does not, it changes nothing.

Draft time waits for no one and runs no clock.

A close or a merge ends the current interval. Nothing is lost by it: every completed reviewer-wait interval is kept, so a closed PR still reports its total time waiting for a reviewer, and history keeps feeding the graph.

## The graph

One chart: how long PRs wait for a reviewer, as a weekly distribution from the repository's first PR to now. A week counts every PR that was ready — open and not draft — and waiting for a reviewer at any point within it; each contributes the longest wait it reached during that week, and for a PR still waiting at the week's sample instant (the week's end, or now for the current week) that is its wait at that instant. The point is that distribution's percentiles. The chart is drawn by a vendored uPlot — one static file, no build step, no CDN.

The percentiles are selectable: p25, p50, p90, p95, p99, and p100, each a chip that toggles its line, with p25, p50, and p95 on by default. The last lit chip will not toggle off. A toggle rewrites the URL in place and adds no history entry. Each percentile keeps one fixed color from a magma ramp — deep purple at p25 rising to hot orange at p100, so the tail burns hottest. Each theme samples the window of the ramp that clears its surface; both windows are validated for monotone lightness, step separation, and contrast, and the exact values are in the mockup. Percentile lines can never cross, so vertical order identifies them as well. Direct labels sit at the line ends, one axis in days, and the scale re-fits whatever is visible. The y-axis defaults to an asinh scale — linear near zero, logarithmic above — so day-scale and year-scale waits share one readable axis and ticks bunch where the data lives; a toggle switches it to linear, encoded in the URL like every filter.

A range selector above the chart limits the visible window: the last 1, 3, 6, or 12 months, the year to date, and all time (the default) — plus a custom window set by dragging across the chart, which zooms to the selection. The selection is encoded in the URL like every filter, changing it updates the chart and the list in place without moving the page, and both axes re-fit the visible window. A month step from a day the target month lacks lands on its last day.

Closed PRs contribute to every week they were open and waiting, which is what keeps the history honest: a mass-close does not erase past neglect.

The chart is interactive: a tooltip follows the pointer showing the week, every visible percentile, and how many PRs were waiting for a reviewer. A dashed vertical line marks the **comparison week** — the baseline the stat block's deltas compare against, four weeks ago by default. Hovering the graph previews the hovered week as the baseline, and the deltas follow live. Clicking a week sets it as the comparison week and swaps the list to that week's snapshot at once, in place; a **Back to now** button undoes it. One quiet line under the chart says what it draws. The same data is available as a plain table for accessibility, and the chart's label and the table's caption name the drawn window.

## The list

Default view: ready PRs, sorted by longest current wait; a sort axis offers newest and oldest instead. Each row is the two-line shape the dashboard uses. Line one is the title. Line two reads the way GitHub's PR list does — `#N opened 24d ago by author`, with the author's avatar beside the name — plus a short note of why it waits where it does. On the right: the approved badge when it applies, the assignee as avatar plus name (`unassigned` in the danger color when there is none — a PR nobody shepherds should pop), a one-word waiting-for pill (`reviewer` / `author`), and the wait clock.

Author and assignee names are colored by write access: green with write access, yellow without, muted when unknown. Avatars come from GitHub's CDN at render time and are not stored.

A closed or merged row keeps its history visible: its clock shows the total time it spent waiting for a reviewer over its life, and it carries no waiting-for pill. Draft rows use the draft pull-request Octicon in the muted color, the way GitHub draws them.

Filters follow the dashboard's grammar — dropdown selectors, axes AND, values within an axis OR, encoded in the URL, defaults on a bare URL:

- **State** — ready (default) / draft / closed / merged / all.
- **Waiting for** — reviewer / author.
- **Approved** — only PRs wearing the badge.
- **Waiting longer than** — 1d / 3d / 1w / 1m; reads the current wait, which closed and merged rows do not have.
- **Author** — has write access / does not.
- **Assignee** — a specific user / unassigned / any; the dropdown offers whoever is assigned now, in snapshots too.
- **Title search** — substring, not fuzzy.

The numbers that were worth boxes are instead doors. The list carries a header row of clickable counts, the way GitHub's Open/Closed counts work — ready, waiting for reviewer, approved, drafts — each a one-click filter shortcut, with the count matching the current view bolded. In a snapshot the header is one plain count — the PRs open at any point that week. The chart's line-end labels carry each visible percentile's value at the drawn window's last week (`p95 25d`). Between the list and the graph sits a stat block — bold numbers, no boxes — in two rows. The first row is the general counts: ready and draft counts, the waiting-for-reviewer count and its share of ready, and the approved-but-unmerged count with the oldest one's wait. The second row is every percentile's current value, all six whether toggled on or not, each with its delta against the comparison week rendered in parentheses — `p50 4d (−1d)` — and a swatch of its chart color; the row leads with the baseline it compares against, named (`vs week of Jul 20 · 4w ago`). That baseline label is a link: it opens the list as that week's snapshot: every PR that was open at any point during that week, now-closed PRs included, plainly marked as history. Each row's clock is the longest wait it reached during that week — the graph's own measure — and the pill names the side that wait ran on; with a waiting-for filter active, the clock is that side's longest wait in the week. A PR still waiting at the week's sample instant shows the wait it had reached there. The rest of the row — state icon, assignees, badge — reads as of the week's end: the list is what left the week, wearing what happened during it. The filters apply to a snapshot the way they apply to now. Wide screens lay the block as two rows; below the width where the percentile row would wrap — measured on the block, around 1,100px, well before the page's own narrow cutover — it becomes two columns, general and percentile side by side. Every span in the block has a fixed width sized for its widest possible content, with tabular numerals, so a moving comparison changes numbers, never positions, and the row never wraps mid-layout.

## Fetching

Pressing Refresh repository fetches, over GraphQL, every PR updated since the repository's stored cursor, newest-updated first, walking until it passes the cursor; each new or changed PR then gets its timeline fetched and stored. The first refresh of a repository backfills every PR from all time. That walk is long, so a press stops when the rate limit falls to a floor Settings configures (1,000 remaining by default), streams its progress — pages walked, PRs updated of the repository's total, rate-limit state — into the same live-run panel the dashboard refresh uses, over the same SSE channel, and stores a resume cursor: a press that stops at the floor loses nothing, and the next press continues where it stopped. The walk resumes by list page, but a timeline already stored whole for an unchanged PR is never fetched twice, so even a page too large for one press finishes across presses. A pull request whose timeline GitHub will not return whole cannot wedge the walk: the fetch marks it unreadable and moves on, the page derives nothing from it and quietly says how many it is skipping, and every later press tries it again until a whole timeline lands. A PR whose snapshot has landed but whose timeline has not — a press stopped at the floor between the two — is skipped and counted the same way until its timeline lands. The page stays interactive throughout, and rows update as results land.

A press is not recorded on the Log page; the Log stays the dashboard's durable record. Insights keeps its own per-repository record instead: the last-refreshed time and the resume cursor.

`authorAssociation` is captured with every PR, review, and comment, and is the default answer to "does this user have write access": owners, members, and collaborators read as write, every other association as not. Where the token has push access to the repository, a targeted collaborator-permission query refines it for assignees, cached per refresh. Neither answer available means unknown. Where the token lacks push access, or the permission cache is empty despite it, the page says so — a quiet warning that write-access colors rest on authorAssociation alone, so approximate colors never masquerade as exact.

Single-user data (avatars, permission lookups) aside, nothing here contacts GitHub outside the button press: no fetch on page load, on repository selection, on rule toggle, or on a timer.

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
- **backfill** = the first, all-time fetch of a repository's PRs; resumable across presses
- **insights store** = the subsystem's own tables; a rebuildable cache of GitHub, not a record

## Invariants

These hold everywhere and outrank any section above that appears to say otherwise. The main design document's invariants continue to govern the dashboard; these govern Insights.

- Insights never writes to GitHub.
- GitHub is contacted only by the Refresh repository button I pressed. Never on page load, on selection, on a toggle, on a timer, or in the background.
- Insights never reads or writes the dashboard's event log, and no dashboard state, clock, or reason ever derives from insights data.
- The insights store is a rebuildable cache; GitHub is its source of truth. Every waiting state, clock, and statistic is derived from the stored timeline, never stored as truth.
- Repeating a refresh changes nothing beyond what actually changed on GitHub.
