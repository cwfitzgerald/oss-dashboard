# CLAUDE.md

## The design document is authoritative

`docs/oss-dashboard-design.md` is the specification. It describes what we are building. This file describes how to work; it does not restate behavior, so that the two cannot drift.

- **Never edit the design document.** Not to clarify, not to fix a typo, not to record something we agreed in conversation.
- Changes to it are proposed to me, approved by me, and only then written. I approve; you do not.
- Once approved and written, the document is what we build against. Code that disagrees with it is a bug in the code.
- If code and document disagree and you cannot tell which is wrong, stop and ask.

## When the document does not answer the question

Say so. Do not resolve it silently.

The failure mode that matters here is a plausible invention: picking a reasonable interpretation, implementing it, and leaving no trace that a decision was made. That produces code that looks specified and isn't. Instead, name the gap, give the options with the tradeoff, and wait. If the answer turns out to be load-bearing, it becomes a proposed change to the document.

Where the document *is* explicit, follow it exactly, including where it forbids something you would otherwise add — cutoffs, backfill limits, extra theming, subcommands.

## Invariants

The document has an Invariants section and it outranks everything else in the document. Reproduced here only because these are the ones an implementation breaks by accident:

- Nothing is ever deleted. The event log is append-only; items move between states.
- This tool never writes to GitHub.
- GitHub is contacted only in direct response to my actions: bulk fetching only via a refresh I pressed; single actions make small targeted queries. Not on a timer, not on startup, not in the background.
- The event log is the only source of truth. Every state, clock, reason, and history entry is derived from it.
- Repeating a refresh changes nothing beyond what actually changed on GitHub.

If a task appears to require breaking one of these, that is the signal to stop, not to find a workaround.

## Stack

- Python, `uv` for dependencies and running. No `pip`, no ad-hoc venv activation.
- SQLite, event sourced.
- GitHub access through a maintained library, not hand-rolled HTTP. Same for anything else with an obvious package.
- GraphQL for bulk state; REST only where GraphQL has no equivalent.
- SSE for all frontend updates. No polling from the browser.
- Frontend is server-rendered HTML plus whatever minimal JS the SSE stream needs. No framework, no build step.

## Environment

- **VCS is jj, not git.** Give `jj` commands. Never `git commit`, `git checkout`, `git rebase`.
- **Shell is Nushell.** Command examples must be valid `nu`, not bash. Watch string interpolation, `$env`, and pipeline semantics.
- Don't run `jj` operations on my behalf unless I ask. Describe the change; I'll land it.

## Frontend reference

`design/row-layout-mockup.html` is the approved row layout — two-line rows, the narrow variant, and the bottom sheet. Primer tokens, light/dark/follow-system. It is a static reference, not code to import; match its structure and spacing rather than copying its markup.

Styling follows GitHub and nothing else. No animation beyond what already exists there, no gradients, no icon libraries beyond Octicon paths. This is a practical tool.

## Working style

- Terse. No preamble, no summary of what you just did unless I asked.
- Show me the diff or the decision, not the narration.
- Verify before claiming: run it, and say what you actually ran.
- When you're uncertain, say you're uncertain. Don't hedge everything.
