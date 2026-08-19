# OSS Maintainership Dashboard

We are building an OSS dashboard to help me manage all my maintainership responsibilities. At its core it is an auto-populating todo list. Items are tracked when I add them manually or when a source triggers them; they become active when evaluation says something is waiting on me. Items marked done become active again when something happens that needs my attention.

Nothing ever gets "removed", things just move between states. This is especially important as it prevents me from losing anything and gives me visibility into everything that changed.

This product is only for me and does not involve the concerns of other people. For now all data will be stored locally. This will change in the future.

## Overall Structure

This will be a python based webserver which serves up an HTML frontend which I interact with. The styling should be compact, github based and be very github forward.

## Data Flow

Items get triggered for evaluation from a variety of sources. This does not intrinsically do anything to the item, merely adds it to the list if it isn't already present, then starts the analysis of its state. A refresh triggers re-evaluation from:

- Notifications
- All issues on exclusive repos
- All PRs on exclusive repos
- All items assigned to me
- All PRs where review is requested from me
- Every tracked open item no other source covers

The last source exists because notifications only arrive for threads I am subscribed to; an item I added by hand in a repo I have no involvement with generates none, and would otherwise never see its own merge. Maintain that set explicitly.

A snooze timer expiring also triggers re-evaluation, locally and without a refresh.

### States

An item is either **active** (on the todo list) or **done**. There is no third state. An item that is triggered, tracked, and evaluated to need no attention is done, with a **synthetic watermark** written at the time of that evaluation. Observed activity never moves an active item to done; only marking done, snoozing, or the item closing or merging do. Snooze is not a state: snoozing suppresses an item until the chosen time. It leaves the list if it was on it, new activity cannot bring it back while the suppression holds, and at the wake time it is simply re-evaluated: unanswered triggers bring it back with their reasons; nothing new means it stays done. Everything else is derived from the event log.

Each item carries a **dismissal watermark**: the timestamp at which it last became done, whether I marked it or the app wrote it synthetically. The attention evaluation only considers events strictly after that watermark. Without this, every item I mark done immediately reappears on the next refresh. The watermark governs *whether* an item is on the list; it has nothing to do with the waiting-time clock below. A synthetic watermark covers only what the tool had already recorded when it wrote it: an event discovered later re-opens the question even if it happened earlier. Explicitly making an item active again rescinds its most recent dismissal watermark: the item re-evaluates as if that done had never been pressed, and surviving triggers return with their original reasons and clock. If nothing is left unanswered, the manual reactivation stands as its own reason with the clock from that moment.

Snoozing does not advance the watermark, and an item that returns from a snooze keeps the priority it had when snoozed.

**Remind me** is a separate action, available on any item: it guarantees the item is active at the chosen time, with its own attention reason — reminder. When the fire brings the item back from done, priority resets to Triage; an item already active when it fires gains the reason and keeps its priority. Where snooze suppresses, a reminder guarantees a return; it does not suppress anything, so earlier activity can still bring the item back sooner. A reminder fires through a standing snooze: at its instant the item returns, and the snooze's remaining suppression ends.

### Evaluation

The evaluation determines a few properties of the item. First, whether it actually needs my attention. The general rule: *someone or something is waiting on me to do something, and I have not done it since they started waiting.* Apply this per event, not once over the item: my most recent action sets a cutoff, and every triggering event later than both that cutoff and the dismissal watermark contributes its reason. An item carries as many reasons as it has unanswered triggers, and a reason re-arms if it triggers again after I act. The list below is closed — these are the reason values the filters and storage use, and adding a condition means adding a value here first:

- Someone requested review from me (directly or via a team) and I have not reviewed since.
- It is assigned to me: the assignment itself is a trigger, and so are any later reply from the author and any push by someone else.
- Someone has pinged me and I have not replied.
- Someone has replied in a thread I participated in.
- I have explicitly made it active again.
- A reminder I set has fired.
- **Exclusive sweep**: it is open in an exclusive repo, where I am the only one who can move anything. This is the one reason that needs nobody to have involved me.

"I have done something" means: submitted a review, commented, pushed a commit, or closed/merged the item. Reactions do not count. Any one of these answers every outstanding trigger at once — the tool does not match actions to the specific requests they satisfy. Answering governs whether a done item returns, the reason pills, and the waiting clock — it never takes an item off the list. An item leaves the list only when I mark it done, snooze it, or it closes or merges. An active item with every trigger answered stays active, showing no reasons and no waiting clock. Exclusive sweep is never answered by activity: its pill and clock stand as long as the item is open. Manually added behaves the same: it stands until I mark the item done. Reminder behaves the same: once fired, it stands until I mark the item done.

A PR or issue that becomes merged or closed marks itself done, with a synthetic watermark at the merge/close time. This is one-shot, not permanent suppression: later activity past that watermark can bring it back like any other item, and so can I.

This also computes how long it has been **waiting on me**. The clock runs from the oldest still-unanswered triggering event across the item's current attention reasons — the moment they started waiting, not the moment I last touched it. For an exclusive sweep the trigger is the item's creation, or its most recent reopen if it has been closed and reopened. Actions taken in this tool do not touch this clock: marking done, snoozing, and changing priority all leave it running, and later activity on an already-waiting item does not reset it. The number answers "how long has someone been waiting on me", not "how long has it been in my list".

Items can be github based, but they can also be plain TODOs tracked the same way.

Priorities stick to each item for as long as it is active. Priorities are "Triage/High/Medium/Low". When an item transitions from done to active it resets to Triage, except on a snooze wake and except when I explicitly reactivate it — a rescinded done restores the priority along with everything else.

## UI Views

### Main View

The front page is in todo list shape, with various sorting and filtering options. At the top is a single field which adds stuff to the list. There are no tabs; what you type is routed by its shape:

- **A single whitespace-free token containing a `#`** → a GitHub item. `#2345` uses the default repository, a settings key holding an owner/name. `wg#2345` matches the token against configured repositories only, case-insensitively, as a closest match: candidates rank exact name, then name prefix, then in-order subsequence of `owner/name`, ties broken toward fewest unmatched characters; the single best candidate wins, and only an exact tie is an error naming the candidates. The field shows what it resolves to live as I type. `gfx-rs/wgpu#2345` is an exact owner/name reference and needs no configuration, which is how external repos are reached.
- **A URL** → dispatched to whichever integration claims that URL pattern. GitHub is the only one today; the routing table exists so others can be added without changing this input.
- **Anything else** → a plain TODO, stored verbatim. Multiple tokens are a TODO even if one of them contains a `#`.

Input that took the GitHub branch but does not resolve is an error, surfaced in the field, not silently downgraded to a TODO. A token whose best matches tie across more than one configured repository is such an error and names the candidates.

Routing is a pure function of the input and the configured repository list, so the field can show what it resolved to before you commit. It re-resolves when that list changes. Adding a GitHub item fetches that one item immediately, so it arrives with its real title, type, and evaluated state; if the fetch fails the item is still tracked as added and fills in on the next refresh.

Grouping should be available by priority as well as by repository. Sorting should be available by the same, plus by waiting time. Triage should sort highest.

The list looks like a github PR list. On the right hand side of each item is a "done" and a "snooze" button. Snooze and Remind me are separate buttons on every row; both menus draw their durations from the same configured presets (see Time presets). In both menus, presets and the explicit date-time only select a time; two buttons at the bottom apply the selection. The snooze menu offers **Snooze** and **Also remind**; the remind menu offers **Remind me** and **Also snooze**. The combined button applies both: quiet until the time, a guaranteed return at it.

This main screen *only* shows active items.

### Refresh

The top bar has a refresh button. It is the only thing in the UI that bulk-fetches from GitHub. Every source fans out in parallel. While it runs, a log panel on the page streams what it is doing — per-source start, completion, item counts, errors, and rate-limit state — over the same SSE channel as everything else. The panel is dismissible and the page stays interactive throughout. Items update as their results land, not in one batch at the end.

### Filters

Filters are GitHub-style dropdown selectors in a bar above the list. Axes combine with AND; values within an axis combine with OR. (This may change later.)

- **State** — active / done / all. Defaults to active.
- **Snooze** — has a pending wake / plain done / waking before a given time. Any value here implies done, and overrides a conflicting State selection rather than intersecting to nothing.
- **Priority** — Triage / High / Medium / Low.
- **Repository** — configured repos, plus a bucket for external one-offs and a bucket for TODOs.
- **Repo kind** — exclusive / shared / external / TODO.
- **Item type** — PR / issue / TODO.
- **Attention reason** — review requested / assigned / mentioned / thread reply / manually added / reminder / exclusive sweep.
- **Waiting longer than** — 1d / 3d / 1w.
- **Title search** — substring, not fuzzy.

The active filter set is encoded in the URL and is entirely optional; a bare URL means defaults. Filters are not persisted anywhere else, so a bookmark is how you keep one.

Do not get fancy with styling other than following GitHub. It should be simple and readable. This is a practical tool not a pretty one.

### Archive

Everything that is done can be seen if you change the filters to things that are not currently visible. By default done items sort by their most recent in-tool action — marking done, snoozing, changing priority. Items that were never acted on in the tool sort by the event that made them done. This is not the waiting clock and shares nothing with it.

Items throughout the app should update themselves immediately when an action is taken on them, and when a refresh or a snooze wake changes their state. Nothing here implies background fetching. I should not need to reload. Use SSE.

## Authentication

The login token should be extracted from `gh`. This token should be used with all further queries. It should be requeried as needed and not stored on disk.

A missing token, or one whose scopes do not include `notifications`, is a hard error: refresh fails and says so rather than silently skipping a source.

## Viewing an Item

If it's a GitHub item, clicking it opens the item on github.com in a new tab and simultaneously opens a small modal in the dashboard. The modal shows the repo/number and the actions: done, snooze, and dismiss. Dismiss closes the modal and nothing else; it never closes the GitHub item. This way, when I come back from the tab, the action I want to take is already in front of me. Done and snooze also close the modal.

## Item History

There should be a button on each item which brings up a modal. This shows the history of that item: when and what caused it to be brought to my attention, and when I marked it done.

On the item itself it should show the time someone has been waiting on me, and every reason it is currently in the list. There's a lot of information on each item so use space wisely.

## Settings

The settings page is a pragmatic screen with all the customization points. This is where theme selection goes: light, dark, or follow-system, using GitHub's palettes. There are no other theming options. The settings are backed by a TOML file, and everything on this screen is also editable there by hand. The file must be robust to human editing even when the UI changes: unknown keys and comments survive a round trip, missing keys fall back to defaults, and the file carries a schema version with migrations. Round-tripping comments rules out `tomllib`, which cannot write at all — use a format-preserving library.

Anything the UI writes goes through the same path as a hand edit, so a settings change never reformats the file or drops a comment I left.

### Repositories

The configuration file and menus will store the list of repositories and what kind they are.

The settings screen has a repository table: add by `owner/name`, remove, and set the kind. The kind control offers exclusive and shared only — external and TODO are derived and never chosen. One configured repo is marked the default, which is the repo a bare `#2345` resolves against.

Adding a repository checks that it exists — a small targeted query, not an import. The exclusive backfill happens on the next refresh, which already sweeps all issues and PRs on exclusive repos, so the import falls out of the normal path rather than being a second thing that contacts GitHub. Changing a repository's kind is recorded against every tracked item in it. Making a repo exclusive arms the sweep from that moment for open items already tracked, with the clock still running from each item's creation.

I have two different kinds of repositories I need to follow. **Shared** repos are those which I share responsibility for. These I need to be aware of anything that I am explicitly mentioned on or asked to participate in. Someone needs to involve me.

**Exclusive** repos are ones where I'm the only maintainer. I need to be notified of everything that happens: all issues made, all PRs. Items I opened myself are tracked like any other but the exclusive sweep is not a reason for them, so they arrive done unless some other reason independently matched.

On first adding an exclusive repo, every currently open issue and PR is imported, mine included. Those that need attention are active at Triage; the rest are done with a synthetic watermark. This is intended; do not add a cutoff or a backfill limit.

Of course anything explicitly added by me should stay on the list until I've marked it done.

### Time presets

The snooze menu on each row is a configured, ordered list of presets. Editing that list — reorder, rename, add, remove — is a settings screen. Two kinds:

- **Offset** — a duration from now. `3 days from now`, `4 hours from now`, `1 week from now`.
- **Named day** — the next occurrence of a weekday, with an optional time. `next Wednesday at 11am`, `next Friday`.

A named-day preset with no time uses the configured default wake time. "Next Friday" means the coming Friday, and if today is Friday it means the one seven days out, never today. Offsets in units of a day or longer preserve wall-clock time across a DST boundary rather than adding a fixed number of hours.

A preset resolves to an absolute instant at the moment I snooze, and that instant is what gets stored. Presets are never re-resolved later, so editing or deleting a preset does not move anything already asleep.

The menu also always offers picking an explicit date and time, which is not a preset and is not configurable away.

## Implementation

Use Python and uv for package management. Don't roll stuff yourself, use packages for GitHub and other things you need.

Storage is SQLite, event sourced: an append-only event log is the source of truth, and item state is derived from it. Item history is a projection of the same log. Observed GitHub activity lands in that same log alongside my in-tool actions.

Items and events both need stable identities, by whatever scheme you like. Refetching the same comment, review, or notification must be recognised as the event already recorded rather than appended again; refresh is repeatable and overlapping sources see the same activity twice.

Fetching from GitHub is manual only. Nothing contacts the GitHub API on a timer, on startup, or in the background; the refresh button owns all bulk fetching; individual actions make only the small targeted queries they need. This is a constraint on outbound API traffic, not on the app's internals — local background work (snooze timers, SSE pushes to the frontend) is fine and expected. Issue conditional requests (`If-Modified-Since` / `ETag`) so unchanged fetches don't consume rate limit. Use notification `since` watermarks and per-repo `updated_at` watermarks; fetch bulk state over GraphQL rather than per-item REST, since exclusive repos would otherwise exhaust the hourly budget.

Snooze expiry needs no API call: a snooze wake is evaluated locally against the clock, so a snoozed item returns to active on its own the moment its timer passes.

There should be a doctor flag. There should not be subcommands yet. Doctor checks:

- `gh` token present, and its scopes include `notifications` (the default `gh` token does not)
- config file parses, and its schema version is understood
- SQLite database present, readable, migrations applied
- GitHub API reachable, and current rate-limit headroom

## Definitions

- **item** = PR/issue/TODO
- **tracked** = present in the database, in either state; everything triggered once is tracked forever
- **active** = on the todo list
- **done** = off the todo list, possibly with a scheduled re-trigger from a snooze
- **trigger** = a source naming an item, which tracks it and starts evaluation but does not by itself make it active
- **refresh** = the manual, user-initiated fan-out across all sources
- **attention reason** = one of the closed set of reasons an item is active: review requested / assigned / mentioned / thread reply / manually added / reminder / exclusive sweep. An item may hold several
- **dismissal watermark** = the timestamp at which an item last became done, marked by me or written synthetically. Evaluation only considers events strictly after it. Governs membership of the list, never the waiting clock
- **waiting clock** = how long someone has been waiting on me, measured from the oldest unanswered triggering event. Untouched by anything I do in this tool
- **repo kind** = **exclusive** / **shared** / **external** / **TODO**. The first two are configured; external is any repo reached by exact `owner/name` without configuration; TODO is a plain TODO with no repo
- **exclusive repo** = a repository that I am the only one responsible for moving anything in, so I need to be aware of *everything* happening
- **shared repo** = a repository I co-maintain, where I only need to be aware of things I am explicitly involved in

## Invariants

These hold everywhere and outrank any section above that appears to say otherwise.

- Nothing is ever deleted. Items move between states; the event log is append-only.
- This tool never writes to GitHub. No closing, merging, commenting, or marking notifications read.
- GitHub is contacted only in direct response to an action I just took, never on a timer, on startup, or in the background. Bulk fetching — sweeping repos, notifications, batches of timelines — happens only in a refresh I pressed; single deliberate actions (adding an item, adding a repository, the doctor check) make only the small targeted queries they need. Local background work — snooze wakes, SSE pushes — is unrestricted.
- The event log is the only source of truth. Every state, history entry, clock, and reason is derived from it.
- Repeating a refresh changes nothing beyond what actually changed on GitHub.
