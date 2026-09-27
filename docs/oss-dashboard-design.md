# OSS Maintainership Dashboard

We are building an OSS dashboard to help me manage all my maintainership responsibilities. At its core it is an auto-populating todo list. An item is tracked when I add it by hand or when a source names it; it becomes active when evaluation finds that something is waiting on me. An item I marked done becomes active again when something happens that needs my attention. An active item stays active until I mark it done, even after everything waiting on me is answered.

No item and no event is ever deleted; items only move between states. This is especially important as it prevents me from losing anything and gives me visibility into everything that changed.

This is a single-user product. Data is stored locally for now.

## Overall Structure

A Python web server serves a compact, GitHub-style HTML interface.

## Data Flow

A source names items for evaluation. Naming an item does not intrinsically do anything to it, merely tracks it if it isn't already tracked, then starts its evaluation. A refresh visits every tracked open item. On top of that it discovers new items from every GitHub source that can name one:

- Notifications
- Every issue and PR on an exclusive repo that changed since the last refresh, closed and merged ones included. The first sweep of a newly added repo takes its open items only (see Repositories)
- All items assigned to me
- All PRs where review is requested from me
- All open PRs I authored

The coverage rule comes first because notifications only arrive for threads I am subscribed to; an item I added by hand in a repo I have no involvement with generates none, and a refresh would otherwise never see that item merge. The app recomputes the set of tracked open items from the event log on every refresh, and contacts nothing to build it. A per-run page budget may defer part of a source's fetch, however large that budget is; successive refreshes always make forward progress from where the last one stopped, so no item is permanently unreachable. The budget is the only thing that may keep a refresh from visiting a tracked open item.

GitHub search returns at most 1,000 results for one query, however many it says match. A search source that reaches that cap records the oldest update time it read. The next refresh asks the same query for that time and older, so the walk continues into the matches the cap hid. When a walk ends without reaching the cap, the source drops the recorded time and the next refresh starts again from the newest matches.

That backfill costs the source its newest matches while it runs: a search reading older matches does not name an item updated today. It never keeps a refresh from visiting a tracked open item, so the budget above is still the only thing that does; what it can hide is a *new* item. The top bar states it for as long as it lasts (see Refresh). Notifications limit the damage, because they name review requests and assignments too, but a search alone does not see the whole picture while it is behind.

A snooze wake and a reminder fire also start a re-evaluation, locally and without a refresh.

### States

An item is either **active** (on the todo list) or **done**. There is no third state. An item that a source named — so it is tracked — and that evaluates to need no attention is done, with a **synthetic watermark**: a dismissal watermark the app writes itself. The app writes it when the item first evaluates to done. A later re-evaluation that again finds no attention does not rewrite or advance it. A close or a merge writes a watermark of its own, at the close or merge time, and that one is not synthetic.

Observed activity never moves an active item to done. Only these do: I mark it done, I snooze it, or the item closes or merges.

Snooze is not a state: snoozing suppresses an item until the chosen time. It leaves the list if it was on it, new activity cannot bring it back while the suppression holds, and at the wake time it is simply re-evaluated: unanswered reasons bring it back with those reasons; nothing unanswered means it stays done. Marking the item done, closing it, merging it, and making it active again each cancel a pending snooze. Everything else is derived from the event log.

Each item carries a **dismissal watermark**: the timestamp written by the most recent of three acts. I mark the item done; the item closes or merges; or the app evaluates the item to need no attention and writes a synthetic watermark. A snooze writes none. The attention evaluation only considers events strictly after the watermark. Without this, every item I mark done immediately reappears on the next refresh. The watermark governs *whether* an item is on the list; it has nothing to do with the waiting clock below. A synthetic watermark is the one exception to "strictly after": it covers only what the app had already recorded when it wrote it, so an event discovered later re-opens the question even if it happened earlier. A watermark from the other two acts has no such exception; it settles everything before its timestamp. Making an item active again rescinds the item's most recent dismissal watermark: the item re-evaluates as if that done had never been pressed, and surviving reasons return with their original triggering events and clock. If nothing is left unanswered, the reactivation is itself the reason, with the clock from that moment.

**Remind me** is a separate action, available on any item: it guarantees the item is active at the chosen time, with its own attention reason — reminder. An item already active when the reminder fires gains that reason. Where a snooze suppresses, a reminder guarantees a return; it does not suppress anything, so earlier activity can still bring the item back sooner. A reminder fires through a snooze that is still in force: at that instant the item returns, and the snooze's remaining suppression ends.

### Evaluation

The evaluation determines whether the item needs my attention. The general rule is: *someone or something is waiting on me, and I have not acted since the wait started.* A review, comment, push, close, or merge by me sets the action cutoff. An answerable triggering event contributes its reason only when it is later than the action cutoff and the dismissal watermark. A standing reason ignores the action cutoff but not the dismissal watermark. Apply these rules to each event. An item carries each reason that has an unanswered triggering event. A later triggering event can re-arm a reason after I act. The list below is closed: the filters and storage use these reason values. Add a value here before adding a condition.

- Someone requested review from me (directly or via a team) and I have not reviewed since. Withdrawing the request clears the reason.
- It is assigned to me: the assignment itself is a triggering event, and so are any later reply from the author and any push by someone else. Withdrawing the assignment clears the reason.
- Someone has mentioned me and I have not replied. A direct mention can re-arm this reason. A team-mention notification arms it once per thread because GitHub does not identify later team mentions in that notification.
- Someone has replied in a thread I participated in — authored, commented on, or reviewed.
- **Watched activity**: someone has commented or reviewed in a tracked item I did not participate in. Nothing has to name me; the item reached my list, so later activity by others returns it.
- **Manually added**: I added the item by hand, or I made it active again and nothing else was left unanswered. One reason value covers both acts. Standing.
- A reminder I set has fired. Standing.
- **Exclusive sweep**: it is open in an exclusive repo, where I am the only one who can move anything. It needs no activity at all. Standing. A reopen re-arms it, and so does the repo becoming exclusive.
- **Authored**: it is an open PR I authored. It needs no activity at all. Standing. A reopen re-arms it.

A reason is either **answerable** or **standing**, and it is answerable unless the list above marks it standing. My activity answers an answerable reason. Activity never answers a standing reason: its pill and clock hold until a new dismissal watermark is written, which means I mark the item done or it closes or merges. Marking done sticks. A snooze writes no watermark, so a standing reason survives a snooze and comes back at the wake.

"I have done something" means: submitted a review, commented, pushed a commit, or closed/merged the item. Reactions do not count. Any one of these answers every outstanding answerable reason at once — the tool does not match actions to the specific requests they satisfy. Answering governs whether a done item returns, the reason pills, and the waiting clock. It never changes list membership. An active item with every reason answered stays active, showing no reasons and no waiting clock.

A PR or issue that becomes merged or closed marks itself done, with its own watermark at the merge/close time. This is one-shot, not permanent suppression: later activity past that watermark can bring it back like any other item, and so can I. A reopen raises no reason of its own outside an exclusive repo: it reopens the item without returning it to the list.

This also computes how long it has been **waiting on me**. The clock runs from the oldest still-unanswered triggering event across the item's current attention reasons — the moment they started waiting, not the moment I last touched it. For an exclusive sweep and for authored, that event is the item's creation, or its most recent reopen if it has been closed and reopened. A repo becoming exclusive arms the sweep but does not move that clock. Nothing I do in this tool answers or advances the clock: marking done, snoozing, and changing priority all leave it running, and later activity on an already-waiting item does not reset it. Two of my actions start a new clock, because each raises a new reason: making an item active again, and a reminder fire. The number answers "how long has someone been waiting on me", not "how long has it been in my list".

Items can be github based, but they can also be plain TODOs tracked the same way.

An item's priority is remembered for its whole life, active or done, and the priority sort and filter use it in both states. The levels are a configured, ordered list, edited in Settings (see Priority levels), which owns the level an item enters at. Nothing changes an item's priority without my action except one reset to the default level, which happens on a done-to-active transition. A snooze wake does not reset it, and making an item active again does not reset it. A reminder fire from done resets it, except when the reminder fires through a snooze, where the priority the snooze preserved holds.

## UI Views

### Main View

The front page is in todo list shape, with various sorting and filtering options. At the top is a single field which adds stuff to the list. There are no tabs; what I type is routed by its shape, and the rules are tried in this order:

- **A URL** → dispatched to whichever integration claims that URL pattern. GitHub is the only one today; the routing table exists so others can be added without changing this input. A URL takes this branch even when it carries a `#` fragment.
- **A single whitespace-free token containing a `#`** → a GitHub item. `#2345` uses the default repository, the one marked default in the repository table. `wg#2345` matches the token against configured repositories only, case-insensitively, as a closest match: candidates rank exact name, then name prefix, then in-order subsequence of `owner/name`, ties broken toward fewest unmatched characters; the single best candidate wins, and only an exact tie is an error naming the candidates. The field shows what it resolves to live as I type. `gfx-rs/wgpu#2345` is an exact owner/name reference and needs no configuration, which is how external repos are reached.
- **Anything else** → a plain TODO, stored verbatim. Multiple tokens are a TODO even if one of them contains a `#`.

Input that took the GitHub branch but does not resolve is an error, surfaced in the field, not silently downgraded to a TODO.

Routing is a pure function of the input and the configured repository list, so the field can show what it resolved to before I commit it. It re-resolves when that list changes. Adding a GitHub item fetches that one item immediately, so it arrives with its real title, type, and reasons; if the fetch fails the item is still tracked as added and fills in on the next refresh. Either way the item is active, because manually added is a standing reason.

Grouping should be available by priority as well as by repository. Sorting should be available by the same, plus by waiting time and by archive order (see Archive). Priority sorts in the configured order of levels. Active views sort by priority by default; views showing only done items sort by archive order by default. An item with no waiting clock sorts last under waiting time. Each group section collapses from its header and shows its item count either way; collapse state is remembered by the browser, not the URL.

The list looks like a github PR list. Every GitHub-backed row names its author on line two — avatar and login, as the Insights rows draw them; a TODO names none. A pull request whose current review decision is an approval or a request for changes wears the matching badge. A draft pull request wears the draft Octicon in the muted colour, the way GitHub draws them. A small copy button sits to the right of the title and puts the item's github.com URL on the clipboard; a TODO has no URL and no button. Each row carries four buttons: done, snooze, remind me, and history. Snooze and Remind me draw their durations from the same configured presets (see Time presets). In both menus, presets and the explicit date-time only select a time; two buttons at the bottom apply the selection. The snooze menu offers **Snooze** and **Also remind**; the remind menu offers **Remind me** and **Also snooze**. The combined button applies both: quiet until the time, a guaranteed return at it.

This main screen shows only active items by default.

### Refresh

The top bar and the **refresh panel** are shared chrome: identical on every page, the Log page and Settings included. The top bar carries the refresh button, which is the only thing in the UI that bulk-fetches from GitHub. Every source fans out in parallel. While it runs, the panel streams what it is doing — per-source start, completion, item counts, errors, and rate-limit state — over the same SSE channel as everything else. The panel closes on request and the page stays interactive throughout. Items update as their results land, not in one batch at the end. The panel is transient; the Log page keeps the durable record of every run. While a search source is reading older matches (see Data Flow), the top bar carries one quiet line naming the sources that are behind and the date they have read back to, because a source that cannot see a new item is a state I have to know I am in. The line is derived from stored state, contacts nothing, and goes when the backfill drains. The top bar also shows the last rate limit any fetch observed — remaining of limit and its reset time, persisted across restarts; when the reset time passes, the display returns to the full limit on its own, without contacting GitHub.

### Log page

The **Log page**, linked from the top bar beside Settings, is the durable record of everything that changed the list, newest first. Its entries come from two records:

- **Fetch runs** — every refresh and every single-item fetch is recorded as a run: when it started and finished, what each source did, counts, warnings, rate-limit state, and the error if it failed. A run that changed nothing is still an entry; the record is what proves it ran. Runs are recorded from now on; runs before this feature existed cannot be reconstructed.
- **Event log entries** — everything else is projected from the event log, so these cover all history: my in-tool actions, snooze wakes, and reminder fires. Entries within a configured window of each other (a setting, default ten minutes) collapse into one — marked 5 done, reprioritized 3 — and expanding shows the per-item lines. A cluster holds one class only: my in-tool actions with my in-tool actions, wakes and fires with wakes and fires.

A run entry expands to the changes it caused, grouped by outcome: became active (with reasons), closed or merged, newly tracked, marked done, and observed without a state change. The groups are disjoint; each item lands in the first of them that fits. These are computed from the event log by comparing each touched item's derived state at the run's boundaries — the run record stores its own outcome and which events of the event log it wrote; everything shown about items is re-derived from the event log. Run records are append-only: never updated after they finish, never deleted. While a refresh is running, the page shows it streaming live over the same SSE channel as the refresh panel. Item lines carry the same copy button after their titles as the main list.

### Filters

Filters are GitHub-style dropdown selectors in a bar above the list. Axes combine with AND; values within an axis combine with OR. (This may change later.) An axis whose values are a named set offers that whole set, in its defined order; the set is defined once elsewhere and is never copied here.

- **State** — active / done / all. Defaults to active.
- **Snooze** — has a pending wake / plain done / waking before a given time. Plain done means done with no pending wake. Any value here implies done, and overrides a conflicting State selection rather than intersecting to nothing.
- **Reminder** — has a pending reminder / none. A reminder can be pending on an active item or on a done one, so this axis implies nothing about state and nothing about the Snooze axis: a done item with a pending reminder and no pending wake is plain done.
- **Priority** — any priority level.
- **Repository** — configured repos, plus a bucket for external one-offs and a bucket for TODOs.
- **Repo kind** — any repo kind.
- **Item type** — any item type.
- **Attention reason** — any attention reason.
- **Waiting longer than** — the dashboard's configured tier thresholds, or a length I type (see Wait clock tiers). The URL carries the length itself, so a value no longer offered as a chip still selects.
- **Search** — substring, not fuzzy, over the title, a TODO's text, the repository name, the number, and the author login.

The active filter set is encoded in the URL and is entirely optional; a bare URL means defaults. Filters are not persisted anywhere else, so a bookmark is how I keep one. The repository half of a row's reference is a link that toggles the Repository filter to that repository; the number half stays plain.

An axis that holds several values at once applies when its menu closes, not on each tick: ticks accumulate in the open menu so a selection over several values costs one move. Escape closes a menu without applying it; every other way out applies. An axis that holds one value applies on the click. Changing any filter replaces the filter bar and the list in place and never reloads the page; the URL still carries the whole state, and every choice is a real link a browser with no script follows one value at a time.

## Unread

An item is **unread** when GitHub activity by someone else was observed after my last read of it; a newly tracked item is unread until its first read. Reading is an act of mine, appended to the event log like every other: opening the item reads it, pressing the token on its row reads it, and marking it done reads it — snoozes, reminders, and priority changes do not. The modal offers **Keep unread**, which closes the modal and stands the item unread again.

The row wears the token at its left edge — an orange dot, its whole cell the click target — and an unread title sits a shade bolder; read rows keep the empty cell, so nothing shifts. The filter bar leads with an **Unread** door in the same orange, a one-value axis in the URL like every filter. When a refresh I pressed finishes and recorded activity by someone else on at least one item, the page turns that filter on in place; a refresh that recorded none changes nothing, whatever was already unread.

Do not get fancy with styling other than following GitHub. It should be simple and readable. This is a practical tool not a pretty one.

### Archive

Everything that is done can be seen if I change the filters to values that are not currently visible. **Archive order** sorts a done item by its most recent in-tool action, and an item never acted on in this tool by the event that made it done. An item with neither — an active item I have never touched — sorts last. Archive order is not the waiting clock and shares nothing with it.

Items throughout the app should update themselves immediately when an action is taken on them, and when a refresh, a snooze wake, or a reminder fire changes their state. Nothing here implies background fetching. I should not need to reload. Use SSE.

## Authentication

The GitHub login token comes from `GH_TOKEN`, then `GITHUB_TOKEN`, then `gh`; the first of the three that holds a value wins. This token should be used with all further queries. It is read again for every operation that contacts GitHub, and it is not stored on disk.

A missing token is a hard error: refresh fails and says so rather than silently skipping a source. A token whose scopes do not include `notifications` is the same hard error, and so is a fine-grained token, which cannot read notifications at all.

## Viewing an Item

Clicking an item's title opens a small modal in the dashboard. If it's a GitHub item, the click also opens the item on github.com in a new tab, and the modal heads with the repo/number; a TODO opens no tab and heads with TODO. Either way the modal offers the same actions: done, snooze, remind me, priority, and close. Its priority dropdown is where I change an item's level, on done items included: choosing a level on a done item makes it active again at that level — a priority change is a triage act, and triage belongs on the list. The same holds anywhere a priority is set. Close closes the modal and nothing else; it never closes the GitHub item. This way, when I come back from the tab, the action I want to take is already in front of me. Done and snooze also close the modal.

## Item History

There should be a button on each item which brings up a modal. This shows the history of that item: every recorded event, oldest first, one line each, with my in-tool actions marked apart from what happened on GitHub.

On the item itself it should show the time someone has been waiting on me, and every reason it is currently in the list. There's a lot of information on each item so use space wisely.

## Settings

The settings page is a pragmatic screen with all the customization points. This is where theme selection goes: light, dark, or follow-system, using GitHub's palettes. The only other colour choice is a wait clock tier's colour (see Wait clock tiers). It also holds the default wake time, which is the time a named-day preset uses in the snooze menu and in the remind menu alike, and the window the Log page collapses entries within. The settings are backed by a TOML file, and everything on this screen is also editable there by hand. The file must be robust to human editing even when the UI changes: unknown keys and comments survive a round trip, missing keys fall back to defaults, and the file carries a schema version with migrations. Round-tripping comments rules out `tomllib`, which cannot write at all — use a format-preserving library.

Anything the UI writes goes through the same path as a hand edit, so a settings change never reformats the file or drops a comment I left.

### Repositories

The settings screen has a repository table: add by `owner/name`, remove, and set the kind. The kind control offers the configured kinds only. One configured repo is marked the default, which is the repo a bare `#2345` resolves against.

Adding a repository checks that it exists — a small targeted query, not a bulk fetch. Changing a repository's kind is recorded against every tracked item in it. Making a repo exclusive arms the sweep from that moment for open items already tracked, with the clock still running from each item's creation, or from its most recent reopen.

Removing a repository removes a setting and nothing else: its tracked items and their events stay in the event log, and the repository reads as external from then on. Removing the default repository hands the default flag to the first repository left. Removing the last one leaves no default at all, and a bare `#2345` is then an error in the add field, as it is before any repository is configured. Removing the repository does not disarm the sweep: items it already covers keep that reason until each is marked done or closes or merges.

Someone has to involve me for an item in a **shared** repo to reach my list. In an **exclusive** repo everything open reaches it. Items I opened myself are tracked like any other but the exclusive sweep is not a reason for them, so they arrive done unless some other reason independently matched.

The first refresh after adding an exclusive repo sweeps the repo's open issues and PRs, mine included, and tracks them all. Every refresh after that sees all updates in the repo, closed and merged items included, which is how an exclusive item's close is observed without a notification. Those that need attention are active; the rest are done with a synthetic watermark. This is intended: never add a date cutoff, because no refresh may skip an item for being old. The page budget in Data Flow is the only bound allowed.

### Priority levels

The priority levels are a configured, ordered list. Each level has a stable identifier, a display name, and a single color; the pill's dot, text, and background are derived from that color and follow the light and dark themes. The configured order is the sort order everywhere. The shipped default list is Triage, High, Medium, Low.

Exactly one level is marked the default: new items enter at it unless the bot level applies, and every done-to-active reset lands on it. The shipped default is Triage.

One level may optionally be marked the bot level. A pull request or issue authored by a bot lands at the bot level instead of the default when it is first tracked with no priority history. This holds wherever items enter, the first sweep of a newly added exclusive repo included. A bot is an author GitHub marks as an app account, or one whose login is in a configured list for bots that are plain user accounts.

Events reference levels by identifier, so renaming a level renames it everywhere, past items included. Removing a level asks for confirmation; items pointing at a removed level display, sort, and filter as the default until I change them — nothing in the event log is rewritten. The settings screen edits all of this: reorder, rename, recolor, add, remove, and choose the default and bot levels.

### Time presets

The snooze and remind menus on each row draw on a configured, ordered list of presets. The settings screen edits that list: reorder, rename, add, remove. Two kinds:

- **Offset** — a duration from now. `3 days from now`, `4 hours from now`, `1 week from now`.
- **Named day** — the next occurrence of a weekday, with an optional time. `next Wednesday at 11am`, `next Friday`.

A named-day preset with no time uses the configured default wake time. "Next Friday" means the coming Friday, and if today is Friday it means the one seven days out, never today. Offsets in units of a day or longer preserve wall-clock time across a DST boundary rather than adding a fixed number of hours.

A preset resolves to an absolute instant at the moment I pick it, in either menu, and that instant is what gets stored. Presets are never re-resolved later, so editing or removing a preset does not move anything already asleep.

Both menus also always offer picking an explicit date and time, which is not a preset and is not configurable away. Both refuse a time that is not in the future, a preset and an explicit date-time alike.

### Wait clock tiers

Two configured lists of tiers, one for the dashboard's waiting clock and one for the insights list's wait clock. They are separate because the two clocks measure different things: how long someone has waited on me, and how long a project has left a pull request. Each tier is a threshold and a single colour, and the list is held in ascending threshold order. A clock takes the colour of the highest tier whose threshold it has reached, and reads muted below the lowest. The colour is derived per theme the way a priority level's colour is (see Priority levels).

The "waiting longer than" filter on each page offers exactly that page's thresholds, each written the way that page writes a clock, and one more slot where I type a length. A typed length is a whole number and one of `m`, `h`, `d`, `w`, `y` — `2h`, `10d`, `3w` — on both pages alike; there is no month unit. An empty tier list colours no clock and leaves that filter with the typed slot and Any alone.

The shipped dashboard list is 3d and 1w. The shipped insights list is 3d and 21d. The settings screen edits both: add, remove, change a threshold, recolor.

### Insights excluded authors

A list of logins whose pull requests Insights excludes (see Excluded authors in the Insights design). The settings screen adds and removes logins. Next to each login it shows how many stored pull requests that login matches, over all repositories in the insights store. This count comes from the stored rows when the page loads and after each change to the list; it is local and contacts GitHub for nothing. This list is separate from the bot list under Priority levels: that list sets where a dashboard item enters, and this one removes a PR from Insights.

### Data management

Two erase buttons, each behind a confirmation that requires typing what it erases. **Erase insights data** drops the insights store; it is a rebuildable cache, so the only cost is the backfill that restores it. **Erase dashboard data** deletes the event log, the run records, and everything derived from them — items, states, clocks, watermarks. That log is the record of my actions and cannot be rebuilt: dones, snoozes, reminders, and history go with it, and the next refresh starts over as a first refresh does. The settings file survives both. Neither button erases while the refresh that writes into it is running; the press is refused and says to wait, because a half-erased store is the one thing an erase must not produce.

Below the erase buttons, Settings says what the SQLite file holds: the total size on disk, the dashboard's share, the insights share, and a per-repository breakdown of both. Measured from the stored rows when the page loads — approximate, local, and no GitHub.

## Implementation

Use Python and uv for package management. Don't roll stuff yourself, use packages for GitHub and other things you need.

Storage is SQLite, event sourced: an append-only event log is the source of truth, and item state is derived from it. Item history is a projection of the same event log. Observed GitHub activity lands in that same event log alongside my in-tool actions.

Items and events both need stable identities, by whatever scheme you like. Refetching the same comment, review, or notification must be recognised as the event already recorded rather than appended again; a refresh is repeatable and overlapping sources see the same activity twice.

Issue conditional requests (`If-Modified-Since` / `ETag`) so unchanged fetches don't consume rate limit. Keep a fetch cursor per notification stream and per repo (`since` and `updated_at`), and fetch bulk state over GraphQL rather than per-item REST, since exclusive repos would otherwise exhaust the hourly budget.

A snooze wake needs no API call: the app re-evaluates the item locally the moment its timer passes. Whether the item returns to the list is that re-evaluation's answer, not the timer's.

There should be a doctor flag. There should not be subcommands yet. Doctor checks every precondition the app needs before it can work: a token from `GH_TOKEN`, `GITHUB_TOKEN`, or `gh`, that it is not fine-grained, and that its scopes include `notifications` (the default `gh` token does not have that scope); the config file's parse and its schema version; the SQLite database's presence, readability, and applied migrations; and GitHub reachability with current rate-limit headroom.

## Definitions

- **item** = PR/issue/TODO
- **tracked** = present in the database, in either state; everything a source names once is tracked forever
- **active** = on the todo list
- **done** = off the todo list, possibly with a scheduled return from a snooze or a reminder
- **source** = something that names items for evaluation. Naming an item tracks it, but does not by itself make it active
- **triggering event** = one recorded event that can raise an attention reason
- **observed activity** = what people did, as read from GitHub: comments, reviews, pushes, assignments, review requests, mentions. The item's own transitions — closed, merged, reopened — are recorded events but are not observed activity
- **in-tool action** = any action I take in this app on an item: mark done, snooze, remind, make active again, change priority. Never a write to GitHub
- **refresh** = the manual, user-initiated fan-out across all sources
- **run** = the durable record of one refresh, or of one single-item fetch
- **attention reason** = one of the closed set of reasons defined in Evaluation. An item may hold several, or none while it is active
- **dismissal watermark** = the timestamp written by the most recent of three acts: I marked the item done, the item closed or merged, or the app wrote a synthetic watermark. A snooze writes none. Its rules are in States
- **synthetic watermark** = a dismissal watermark the app wrote itself, because the item evaluated to need no attention. A close or a merge writes its own watermark, which is not this. Only a synthetic watermark carries the exception to "strictly after"
- **waiting clock** = how long someone has been waiting on me. Its rules are in Evaluation
- **event log** = the append-only log of every event, and the source of truth. The **Log page** shows it; the **refresh panel** is the transient in-page stream during a refresh
- **repo kind** = **exclusive** / **shared** / **external** / **TODO**. The first two are configured; external is any repo reached by exact `owner/name` without configuration; TODO is a plain TODO with no repo
- **exclusive repo** = a repository that I am the only one responsible for moving anything in, so I need to be aware of *everything* happening
- **shared repo** = a repository I co-maintain, where I only need to be aware of things I am explicitly involved in

## Invariants

These hold everywhere and outrank any section above that appears to say otherwise.

- Nothing is ever deleted by the tool. Items move between states; the event log is append-only. Settings can remove a repository, a priority level, or a preset; that removes a setting, never an item and never an event. The Data management erasures are the one exception: whole, deliberate, pressed by me — never partial, never automatic.
- This tool never writes to GitHub. No closing, merging, commenting, or marking notifications read.
- GitHub is contacted only in direct response to an action I just took, never on a timer, on startup, or in the background. Bulk fetching — sweeping repos, notifications, batches of timelines — happens only in a refresh I pressed; single deliberate actions (adding an item, adding a repository, the doctor check) make only the small targeted queries they need. Local background work — snooze wakes, reminder fires, SSE pushes — is unrestricted.
- The event log is the only source of truth. Every state, history entry, clock, and reason is derived from it. Run records are the one exception: they are observations of fetch mechanics, recorded beside the event log. They derive no item state, they are append-only, and they reconstruct nothing from before the feature existed.
- Repeating a refresh changes no derived item data unless GitHub changed. Refresh metadata and run records can change.
