"""Pages, actions, settings writes and the SSE stream.

The app is driven in-process over `httpx.ASGITransport`, which keeps the
store's single SQLite connection on the thread that opened it. The SSE test
needs a real socket, because that transport buffers a response to completion
and an event stream never completes.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import uvicorn

from oss_dashboard.bus import Bus
from oss_dashboard.config import Config, PriorityLevel, WaitTier
from oss_dashboard.evaluate import Projection
from oss_dashboard.lengths import LENGTH_PATTERN
from oss_dashboard.events import (
    AttentionReason,
    Event,
    EventKind,
    ItemIdentity,
    ItemState,
    ItemType,
    RepoKind,
    utcnow,
)
from oss_dashboard.routing import GitHubRef, route
from oss_dashboard.runs import RunOutcome, RunReport
from oss_dashboard.service import Service
from oss_dashboard.snooze import local_timezone
from oss_dashboard.store import Store
from oss_dashboard.web import create_app
from oss_dashboard.web.display import ICONS
from oss_dashboard.web.routes import SETTINGS_SECTIONS

CONFIG_WITH_COMMENTS = """\
# Kept by hand. This comment must survive every settings write.
schema_version = 1

[ui]
theme = "system"  # trailing comment

[unknown_section]
keep_me = true

[[repositories]]
owner = "gfx-rs"
name = "wgpu"
kind = "shared"
default = true

[[repositories]]
owner = "connorf"
name = "solo"
kind = "exclusive"
"""


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@dataclass
class Harness:
    app: object
    service: Service
    config: Config
    path: Path


@pytest.fixture
def web(tmp_path: Path) -> Harness:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_WITH_COMMENTS, encoding="utf-8")
    config = Config.load(path)
    store = Store(tmp_path / "data.db")
    service = Service(store, config, Bus())
    return Harness(
        app=create_app(service), service=service, config=config, path=path
    )


def client(harness: Harness) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=harness.app), base_url="http://dash"
    )


def form_headers() -> dict[str, str]:
    return {"accept": "application/json"}


def rendered_list(page: str) -> str:
    """Just the list, so the topbar's own markup cannot answer for a row."""
    return page[page.index('id="list"') :]


def waiting_menu(page: str) -> list[str]:
    """The lengths the waiting dropdown offers, in order. Not the Any link."""
    block = page[page.index("Waiting &gt;") :]
    return re.findall(
        r'<a class="mi(?: on)?"[^>]*>([^<]+)</a>', block[: block.index("</details>")]
    )


def add_repository_form(page: str) -> str:
    """Just the add-repository form, not the per-repo ones above it."""
    start = page.index('action="/settings/repositories/add"')
    return page[start : page.index("</form>", start)]


# --- pages --------------------------------------------------------------------


@pytest.mark.anyio
async def test_index_and_settings_render(web: Harness) -> None:
    async with client(web) as http:
        index = await http.get("/")
        assert index.status_code == 200
        assert "Maintainership" in index.text
        assert 'id="list"' in index.text
        settings = await http.get("/settings")
        assert settings.status_code == 200
        assert "gfx-rs/wgpu" in settings.text


@pytest.mark.anyio
async def test_the_stored_rate_limit_is_on_every_page_as_it_loads(
    web: Harness,
) -> None:
    """The top bar says what the last fetch saw whether or not one is running."""
    reset = web.service.now() + timedelta(minutes=20)
    web.service.store.record_rate_limit(3214, 5000, reset)
    local = reset.astimezone(local_timezone()).strftime("%H:%M")

    async with client(web) as http:
        for path in ("/", "/insights", "/log", "/settings"):
            page = (await http.get(path)).text
            assert f"rate limit 3,214/5,000 · resets {local}" in page
            assert f'data-reset-at="{reset.isoformat()}"' in page
            assert 'data-limit="5000"' in page


@pytest.mark.anyio
async def test_a_page_loaded_after_the_reset_shows_the_full_limit(
    web: Harness,
) -> None:
    """Clock arithmetic, not a fetch: the budget comes back on its own."""
    web.service.store.record_rate_limit(
        12, 5000, web.service.now() - timedelta(minutes=1)
    )

    async with client(web) as http:
        page = (await http.get("/")).text

    assert "rate limit 5,000/5,000" in page
    assert "· resets" not in page


@pytest.mark.anyio
async def test_a_page_says_nothing_about_a_limit_no_fetch_has_seen(
    web: Harness,
) -> None:
    async with client(web) as http:
        page = (await http.get("/")).text

    assert "rate limit" not in page
    assert "data-limit" not in page


@pytest.mark.anyio
async def test_pages_are_never_cached(web: Harness) -> None:
    """Back/forward must refetch: a bfcache snapshot goes stale the moment the
    event log changes underneath it."""
    async with client(web) as http:
        index = await http.get("/")
        settings = await http.get("/settings")
        assert index.headers["cache-control"] == "no-store"
        assert settings.headers["cache-control"] == "no-store"


@pytest.mark.anyio
async def test_the_list_fragment_is_the_list_the_page_rendered(web: Harness) -> None:
    """What a reopened stream re-reads: the same fragment, under the same filters."""
    web.service.add_manual_item("on the list")
    filed = web.service.add_manual_item("filed away")
    web.service.mark_done(filed.item_id)

    async with client(web) as http:
        fragment = await http.get("/list")
        assert 'id="list"' in fragment.text
        assert "<html" not in fragment.text
        assert "on the list" in fragment.text
        assert "filed away" not in fragment.text

        archive = (await http.get("/list", params={"state": "done"})).text
        assert "filed away" in archive
        assert "on the list" not in archive

        assert 'id="list-wrap"' in (await http.get("/")).text


@pytest.mark.anyio
async def test_fragments_are_never_cached(web: Harness) -> None:
    """A cached fragment would answer for a row the log has already moved."""
    item = web.service.add_manual_item("fresh please")
    async with client(web) as http:
        for path, params in (
            ("/list", {}),
            ("/insights/list", {}),
            ("/log/feed", {}),
            ("/items/modal", {"id": item.item_id}),
            ("/items/history", {"id": item.item_id}),
            ("/api/resolve", {"q": "#1"}),
            ("/settings/priorities/confirm-remove", {"id": "low"}),
        ):
            response = await http.get(path, params=params)
            assert response.status_code == 200, path
            assert response.headers["cache-control"] == "no-store", path


@pytest.mark.anyio
async def test_the_refresh_control_is_the_same_on_every_page(web: Harness) -> None:
    """One button and one panel, shared chrome rather than a per-page override."""
    async with client(web) as http:
        for path in ("/", "/insights", "/log", "/settings"):
            page = (await http.get(path)).text
            for marker in (
                'id="refresh"',
                'id="ratelimit"',
                # The panel is the run card, the same one on every page. It ships
                # plain; the script marks it live while a fetch runs.
                '<div class="entry run refresh-panel" id="log" hidden>',
                'id="log-rest"',
                'id="log-body"',
                'id="log-dismiss"',
                'data-unavailable="1"',  # no integration is wired up here
            ):
                assert marker in page, f"{marker} missing from {path}"
            assert page.count('id="log-body"') == 1, path


@pytest.mark.anyio
async def test_main_list_shows_only_active_items(web: Harness) -> None:
    active = web.service.add_manual_item("still waiting on me")
    done = web.service.add_manual_item("already handled")
    web.service.mark_done(done.item_id)

    async with client(web) as http:
        page = (await http.get("/")).text
        assert "still waiting on me" in page
        assert "already handled" not in page

        archive = (await http.get("/?state=done")).text
        assert "already handled" in archive
        assert "still waiting on me" not in archive

        both = (await http.get("/?state=all")).text
        assert "already handled" in both and "still waiting on me" in both
    assert web.service.projection(active.item_id).state is ItemState.ACTIVE


@pytest.mark.anyio
async def test_a_snooze_filter_overrides_a_conflicting_state(web: Harness) -> None:
    item = web.service.add_manual_item("wide awake")
    async with client(web) as http:
        page = (await http.get("/?state=active&snooze=pending")).text
    assert "wide awake" not in page
    assert web.service.projection(item.item_id).state is ItemState.ACTIVE


@pytest.mark.anyio
async def test_title_search_and_priority_filter(web: Harness) -> None:
    web.service.add_manual_item("occlusion query support")
    other = web.service.add_manual_item("wayland surface loss")
    web.service.set_priority(other.item_id, "high")

    async with client(web) as http:
        found = (await http.get("/?q=occlusion")).text
        assert "occlusion query support" in found
        assert "wayland surface loss" not in found
        high = (await http.get("/?priority=high")).text
        assert "wayland surface loss" in high
        assert "occlusion query support" not in high


@pytest.mark.anyio
async def test_the_search_reads_the_repository_number_and_author(web: Harness) -> None:
    """The whole row is searchable, not only its words: the reference and the
    author are on screen beside the title and read the same way."""
    from conftest import ev

    item = ItemIdentity.for_github("gfx-rs", "naga", 7331, ItemType.PR)
    author = "jmartin-dev"
    web.service.record_observed(
        item,
        [
            ev(item, EventKind.ITEM_CREATED, utcnow(), actor=author, title="hlsl"),
            ev(item, EventKind.REVIEW_REQUESTED, utcnow(), actor=author),
        ],
    )
    web.service.add_manual_item("write the changelog")

    async with client(web) as http:
        for needle in ("naga", "gfx-rs%2Fnaga", "7331", "%237331", "JMARTIN-DEV"):
            rows = rendered_list((await http.get(f"/?q={needle}")).text)
            assert "gfx-rs/naga" in rows, needle
            assert "write the changelog" not in rows, needle
        # The TODO has no repository, number or author; its text is what it has.
        todo = rendered_list((await http.get("/?q=changelog")).text)
        assert "write the changelog" in todo
        assert "gfx-rs/naga" not in todo
        empty = rendered_list((await http.get("/?q=no+row+says+this")).text)
        assert "write the changelog" not in empty
        assert "gfx-rs/naga" not in empty


@pytest.mark.anyio
async def test_the_repository_half_of_a_reference_toggles_the_repository_filter(
    web: Harness,
) -> None:
    """One unbroken token: the repository is the link, `#N` is plain beside it."""
    web.service.add_github_item(GitHubRef("gfx-rs", "wgpu", 7331))

    async with client(web) as http:
        rows = rendered_list((await http.get("/")).text)
        filtered = rendered_list((await http.get("/?repo=gfx-rs%2Fwgpu")).text)

    assert (
        '<span><a class="ref" href="?repo=gfx-rs%2Fwgpu"'
        ' title="Filter by gfx-rs/wgpu">gfx-rs/wgpu</a>#7331</span>'
    ) in rows
    # Pressing the same link again clears the axis instead of repeating it.
    assert '<a class="ref" href="?" title="Filter by gfx-rs/wgpu">' in filtered


@pytest.mark.anyio
async def test_an_external_one_off_links_to_the_external_bucket(
    web: Harness,
) -> None:
    """The Repository axis matches an unconfigured repository only by bucket, so
    the link toggles the bucket: its own name would select nothing."""
    web.service.add_github_item(GitHubRef("bevyengine", "bevy", 19204))

    async with client(web) as http:
        rows = rendered_list((await http.get("/")).text)
        by_name = rendered_list((await http.get("/?repo=bevyengine%2Fbevy")).text)
        by_bucket = rendered_list((await http.get("/?repo=external")).text)

    assert (
        '<a class="ref" href="?repo=external" title="Filter by external one-offs">'
        "bevyengine/bevy</a>#19204"
    ) in rows
    assert "bevyengine/bevy</a>#19204" not in by_name
    assert "bevyengine/bevy</a>#19204" in by_bucket


@pytest.mark.anyio
async def test_a_todo_row_has_no_repository_link(web: Harness) -> None:
    """A plain TODO is in no repository at all, so there is nothing to toggle."""
    web.service.add_manual_item("write the audit scope")

    async with client(web) as http:
        rows = rendered_list((await http.get("/")).text)

    assert "write the audit scope" in rows
    assert 'class="ref"' not in rows
    assert "<span>—</span>" in rows


def _one_row(rows: str, needle: str) -> str:
    """The one row that mentions `needle`, so ordering within it can be read."""
    start = rows.rindex('<div class="row', 0, rows.index(needle))
    end = rows.find('<div class="row', start + 1)
    return rows[start:] if end < 0 else rows[start:end]


def _observed_pull_request(
    web: Harness,
    number: int,
    author: str,
    *,
    decision: str | None = None,
    draft: bool = False,
    merged: bool = False,
) -> None:
    """One pull request on the list, seeded the way a refresh would record it."""
    from conftest import ev

    item = ItemIdentity.for_github("gfx-rs", "wgpu", number, ItemType.PR)
    events = [
        ev(
            item,
            EventKind.ITEM_CREATED,
            utcnow(),
            actor=author,
            title=f"pr {number}",
        ),
        ev(
            item,
            EventKind.ITEM_METADATA,
            utcnow(),
            title=f"pr {number}",
            review_decision=decision,
            is_draft=draft,
        ),
        ev(item, EventKind.REVIEW_REQUESTED, utcnow(), actor=author),
    ]
    if merged:
        events.append(ev(item, EventKind.MERGED, utcnow()))
    web.service.record_observed(item, events)


@pytest.mark.anyio
async def test_a_github_row_names_its_author_and_a_todo_names_none(
    web: Harness,
) -> None:
    """Line two says who wrote the item — avatar and login, as the Insights rows
    draw them. A TODO has no author, so it gets no byline at all."""
    _observed_pull_request(web, 7331, "inner-daemons")
    web.service.add_manual_item("write the audit scope")

    async with client(web) as http:
        rows = rendered_list((await http.get("/")).text)

    assert (
        '<span class="byline">'
        '<img class="avatar" src="https://github.com/inner-daemons.png?size=40" alt="">'
        "inner-daemons</span>"
    ) in rows
    # One byline on the page, and the TODO's row is the one without it.
    assert rows.count('class="byline"') == 1
    # It follows the reference on the same line, not the title above it.
    row = _one_row(rows, 'class="byline"')
    assert row.index("#7331</span>") < row.index('class="byline"')


@pytest.mark.anyio
async def test_a_decided_pull_request_wears_the_matching_badge(web: Harness) -> None:
    """Only the two decisions get a badge. A pull request nobody has decided on
    wears none rather than an empty one."""
    _observed_pull_request(web, 7331, "alice", decision="approved")
    _observed_pull_request(web, 7290, "bob", decision="changes-requested")
    _observed_pull_request(web, 7205, "carol")

    async with client(web) as http:
        rows = rendered_list((await http.get("/")).text)

    assert '<span class="approved">approved</span>' in rows
    assert '<span class="changes">changes requested</span>' in rows
    assert rows.count('class="approved"') == 1
    assert rows.count('class="changes"') == 1
    # The badge sits at the end of the line, after the reasons.
    row = _one_row(rows, 'class="approved"')
    assert row.index(">review requested</span>") < row.index('class="approved"')


@pytest.mark.anyio
async def test_a_draft_row_wears_the_muted_draft_octicon(web: Harness) -> None:
    """The way GitHub draws them: the draft glyph in the muted colour while the
    pull request is open, and the glyph for how it settled once it is not."""
    _observed_pull_request(web, 7331, "alice", draft=True)
    _observed_pull_request(web, 7290, "bob")
    _observed_pull_request(web, 7205, "carol", draft=True, merged=True)

    async with client(web) as http:
        rows = rendered_list((await http.get("/?state=all")).text)

    draft_glyph = (
        '<svg class="icon draft" viewBox="0 0 16 16" aria-hidden="true">'
        f'{ICONS["draft"]}</svg>'
    )
    assert _one_row(rows, "pr 7331").count(draft_glyph) == 1
    # Only the draft. An open pull request that is not one stays green.
    assert rows.count('class="icon draft"') == 1
    assert 'class="icon open"' in _one_row(rows, "pr 7290")
    assert 'class="icon merged"' in _one_row(rows, "pr 7205")
    # The class is what makes it muted, so the rule behind it has to be there.
    assert ".type .draft { fill:var(--muted); }" in _app_css()


@pytest.mark.anyio
async def test_a_github_title_carries_a_copy_button_and_a_todo_does_not(
    web: Harness,
) -> None:
    """The button sits to the right of the title and holds the item's URL;
    a TODO has no URL, so it has no button."""
    _observed_pull_request(web, 7331, "alice")
    web.service.add_manual_item("write the audit scope")

    async with client(web) as http:
        rows = rendered_list((await http.get("/")).text)

    row = _one_row(rows, "pr 7331")
    # The same URL the title links: the /issues form until a refresh records
    # the real one, which GitHub redirects either way.
    assert 'data-copy="https://github.com/gfx-rs/wgpu/issues/7331"' in row
    assert row.index('class="title"') < row.index("data-copy=")
    assert rows.count('class="copybtn"') == 1

    # The page writes the clipboard itself and swaps to the check for a moment.
    assert "navigator.clipboard.writeText" in _app_js()
    css = _app_css()
    assert ".copybtn .check { display:none; }" in css
    assert ".copybtn.copied .check { display:block; fill:var(--success); }" in css


# --- unread -------------------------------------------------------------------


@pytest.mark.anyio
async def test_the_unread_door_leads_the_bar_and_counts_what_it_hides(
    web: Harness,
) -> None:
    unread = web.service.add_manual_item("not yet seen")
    seen = web.service.add_manual_item("already seen")
    web.service.mark_read(seen.item_id)

    async with client(web) as http:
        page = (await http.get("/")).text
        assert 'id="unread-door"' in page
        assert page.index('id="unread-door"') < page.index("State:")
        assert 'aria-pressed="false"' in page
        assert '<span class="count">1</span>' in page

        behind = (await http.get("/?unread=1")).text
        rows = rendered_list(behind)
        assert "not yet seen" in rows
        assert "already seen" not in rows
        assert 'id="unread-door" aria-pressed="true"' in behind

        # The door's own colour has to exist in both palettes.
        css = _app_css()
        assert css.count("--unread:") >= 2

    assert unread.unread is True


@pytest.mark.anyio
async def test_the_token_marks_read_and_the_modal_takes_it_back(
    web: Harness,
) -> None:
    item = web.service.add_manual_item("look at me")

    async with client(web) as http:
        rows = rendered_list((await http.get("/")).text)
        row = _one_row(rows, "look at me")
        assert 'class="row is-unread"' in row
        assert '<button class="readcell" type="button" data-action="read"' in row

        assert (
            await http.post("/items/read", data={"item_id": item.item_id})
        ).status_code == 204
        rows = rendered_list((await http.get("/")).text)
        row = _one_row(rows, "look at me")
        assert "is-unread" not in row
        # A read row keeps the empty cell so nothing shifts.
        assert '<span class="readcell"><span class="dot"></span></span>' in row

        assert (
            await http.post("/items/unread", data={"item_id": item.item_id})
        ).status_code == 204
        assert web.service.projection(item.item_id).unread is True

        missing = await http.post("/items/read", data={"item_id": "no-such-item"})
        assert missing.status_code == 404


@pytest.mark.anyio
async def test_the_modal_offers_keep_unread_and_the_page_wires_the_reads(
    web: Harness,
) -> None:
    item = web.service.add_manual_item("keep me unread")

    async with client(web) as http:
        modal = await http.get("/items/modal", params={"id": item.item_id})
        assert 'data-action="keep-unread"' in modal.text
        assert ">Keep unread<" in modal.text

    js = _app_js()
    # Opening an item is the read; the unread view re-applies itself only
    # after a refresh this page pressed.
    assert "'/items/read'" in js
    assert "'/items/unread'" in js
    assert "pressedRefreshHere" in js
    assert "function autoUnread" in js
    assert "pressedRefreshHere && msg.unread > 0" in js
    # The door sits outside the list fragment, so the page keeps its count.
    assert "function syncDoor" in js


# --- the add field ------------------------------------------------------------


@pytest.mark.anyio
async def test_resolve_reports_what_the_field_would_do(web: Harness) -> None:
    async with client(web) as http:
        bare = (await http.get("/api/resolve", params={"q": "#2345"})).json()
        assert bare == {"kind": "github", "display": "gfx-rs/wgpu#2345"}

        exact = (await http.get("/api/resolve", params={"q": "bevyengine/bevy#19204"})).json()
        assert exact["display"] == "bevyengine/bevy#19204"

        todo = (await http.get("/api/resolve", params={"q": "write the audit scope"})).json()
        assert todo == {"kind": "todo", "display": "write the audit scope"}

        url = (
            await http.get(
                "/api/resolve", params={"q": "https://github.com/gfx-rs/wgpu/pull/7331"}
            )
        ).json()
        assert url == {"kind": "github", "display": "gfx-rs/wgpu#7331"}

        empty = (await http.get("/api/resolve", params={"q": "  "})).json()
        assert empty == {"kind": "empty"}


@pytest.mark.anyio
async def test_resolve_surfaces_routing_errors(web: Harness) -> None:
    web.config.add_repository("gfx-rs", "wgsl", RepoKind.SHARED)
    async with client(web) as http:
        ambiguous = (await http.get("/api/resolve", params={"q": "w#12"})).json()
        assert ambiguous["kind"] == "error"
        assert ambiguous["code"] == "ambiguous_prefix"
        assert set(ambiguous["candidates"]) == {"gfx-rs/wgpu", "gfx-rs/wgsl"}

        missing = (await http.get("/api/resolve", params={"q": "zzz#12"})).json()
        assert missing["code"] == "no_matching_repository"

        malformed = (await http.get("/api/resolve", params={"q": "wg#notanumber"})).json()
        assert malformed["code"] == "malformed_reference"


@pytest.mark.anyio
async def test_adding_items(web: Harness) -> None:
    async with client(web) as http:
        todo = await http.post("/add", data={"text": "write the audit scope"}, headers=form_headers())
        assert todo.status_code == 200
        gh = await http.post("/add", data={"text": "wg#7412"}, headers=form_headers())
        assert gh.json() == {"kind": "github", "display": "gfx-rs/wgpu#7412"}
        bad = await http.post("/add", data={"text": "zzz#1"}, headers=form_headers())
        assert bad.status_code == 400
        assert bad.json()["code"] == "no_matching_repository"

        page = (await http.get("/")).text
    assert "write the audit scope" in page
    assert "gfx-rs/wgpu#7412" in page
    assert web.service.store.item_count() == 2


@pytest.mark.anyio
async def test_a_failed_add_comes_back_to_the_same_view_carrying_the_error(
    web: Harness,
) -> None:
    """Without JavaScript the error still lands in the field, and the view holds."""
    async with client(web) as http:
        response = await http.post(
            "/add",
            data={"text": "zzz#1"},
            headers={"referer": "http://dash/?priority=high&group=repository"},
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert "priority=high" in str(response.url)
        assert "group=repository" in str(response.url)
        assert "no configured repository matches" in response.text
        assert 'value="zzz#1"' in response.text
        assert web.service.store.item_count() == 0

        # The same view survives a successful add, without the error tagging
        # along. A TODO enters at the default level, so this view cannot show it
        # and the redirect says that instead.
        added = await http.post(
            "/add",
            data={"text": "write the audit scope"},
            headers={"referer": "http://dash/?priority=high&add_error=stale"},
        )
    location = added.headers["location"]
    assert location.startswith("/?priority=high")
    assert "add_error" not in location
    assert "add_note=added" in location


@pytest.mark.anyio
async def test_an_add_the_current_view_cannot_show_says_so(web: Harness) -> None:
    """The row arrives over SSE, and a row that does not match is never sent, so
    nothing else would tell me the add worked."""
    async with client(web) as http:
        hidden = await http.post(
            "/add",
            data={"text": "write the audit scope"},
            headers={**form_headers(), "referer": "http://dash/?state=done"},
        )
        assert hidden.json()["add_note"] == "added; not shown by the current filters"

        shown = await http.post(
            "/add",
            data={"text": "this one is visible"},
            headers={**form_headers(), "referer": "http://dash/"},
        )
        assert "add_note" not in shown.json()

        # Without JavaScript the same remark rides back on the URL.
        plain = await http.post(
            "/add",
            data={"text": "and a third"},
            headers={"referer": "http://dash/?state=done"},
        )
        page = (await http.get(plain.headers["location"])).text

    assert "not shown by the current filters" in page
    assert web.service.store.item_count() == 3


@pytest.mark.anyio
async def test_adding_a_github_item_fetches_nothing_without_an_integration(
    web: Harness,
) -> None:
    """No `fetch_item_fn`: the item is tracked and fills in on the next refresh."""
    async with client(web) as http:
        await http.post("/add", data={"text": "wg#7412"}, headers=form_headers())
    kinds = {event.kind.value for event in web.service.store.all_events()}
    assert kinds == {"tool.item_added"}


@dataclass
class FetchOutcome:
    """Stands in for `ItemFetchResult`, which this package knows nothing about.

    It answers `run_report` and nothing else, because that protocol is the whole
    contract between the web layer and a fetch.
    """

    ok: bool
    error: str | None = None

    def run_report(self) -> RunReport:
        return RunReport(RunOutcome(items_seen=1, error=self.error))


def with_fetch(tmp_path: Path, outcome: object) -> tuple[Harness, list]:
    """A harness whose add field fetches, and the refs the fetch was handed.

    `outcome` is returned by the stub, or raised if it is an exception.
    """
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_WITH_COMMENTS, encoding="utf-8")
    config = Config.load(path)
    service = Service(Store(tmp_path / "data.db"), config, Bus())
    calls: list = []

    async def fetch_item_fn(ref, collector=None):
        calls.append(ref)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return (
        Harness(
            app=create_app(service, fetch_item_fn=fetch_item_fn),
            service=service,
            config=config,
            path=path,
        ),
        calls,
    )


@pytest.mark.anyio
async def test_adding_a_github_item_fetches_that_one_item(tmp_path: Path) -> None:
    web, calls = with_fetch(tmp_path, FetchOutcome(ok=True))
    async with client(web) as http:
        added = await http.post(
            "/add", data={"text": "wg#7412"}, headers=form_headers()
        )
        await http.post(
            "/add", data={"text": "write the audit scope"}, headers=form_headers()
        )

    assert added.status_code == 200
    assert "add_error" not in added.json()
    assert [str(ref) for ref in calls] == ["gfx-rs/wgpu#7412"]  # not the TODO
    assert web.service.store.item_count() == 2


@pytest.mark.anyio
async def test_a_fetch_result_that_answers_only_the_protocol_is_enough(
    tmp_path: Path,
) -> None:
    """`run_report` is the whole contract, so a result with nothing else on it
    must not be able to fail the route."""

    class BareResult:
        def run_report(self) -> RunReport:
            return RunReport(RunOutcome(items_seen=1, items_recorded=1))

    web, calls = with_fetch(tmp_path, BareResult())
    async with client(web) as http:
        added = await http.post(
            "/add", data={"text": "wg#7412"}, headers=form_headers()
        )

    assert added.status_code == 200
    assert "add_error" not in added.json()
    assert [str(ref) for ref in calls] == ["gfx-rs/wgpu#7412"]
    assert web.service.store.run_count() == 1


@pytest.mark.anyio
async def test_a_fetch_result_that_answers_nothing_at_all_is_still_a_run(
    tmp_path: Path,
) -> None:
    """Not the protocol either. It still happened, so it is still recorded."""
    web, _ = with_fetch(tmp_path, object())
    async with client(web) as http:
        added = await http.post(
            "/add", data={"text": "wg#7412"}, headers=form_headers()
        )

    assert added.status_code == 200
    assert web.service.store.run_count() == 1
    assert web.service.store.runs()[0].ok


@pytest.mark.anyio
async def test_a_failed_fetch_still_leaves_the_item_added(tmp_path: Path) -> None:
    web, _ = with_fetch(
        tmp_path, FetchOutcome(ok=False, error="no such issue or pull request")
    )
    async with client(web) as http:
        added = await http.post(
            "/add", data={"text": "wg#7412"}, headers=form_headers()
        )
        assert added.status_code == 200
        assert added.json()["add_error"] == (
            "added; fetch failed: no such issue or pull request"
        )
        assert "gfx-rs/wgpu#7412" in (await http.get("/")).text

        # Without JavaScript the same complaint rides back on the URL, and the
        # view holds.
        redirected = await http.post(
            "/add",
            data={"text": "wg#7413"},
            headers={"referer": "http://dash/?priority=high"},
        )

    location = redirected.headers["location"]
    assert "priority=high" in location
    assert "add_error=added" in location
    assert "add_text" not in location  # the item is added; do not offer a retry
    assert web.service.store.item_count() == 2


@pytest.mark.anyio
async def test_a_fetch_that_raises_does_not_lose_the_add(tmp_path: Path) -> None:
    web, _ = with_fetch(tmp_path, RuntimeError("the network fell over"))
    async with client(web) as http:
        added = await http.post(
            "/add", data={"text": "wg#7412"}, headers=form_headers()
        )
    assert added.status_code == 200
    assert "the network fell over" in added.json()["add_error"]
    assert web.service.store.item_count() == 1


# --- row actions --------------------------------------------------------------


@pytest.mark.anyio
async def test_done_and_reactivate(web: Harness) -> None:
    item = web.service.add_manual_item("mark me")
    async with client(web) as http:
        assert (
            await http.post("/items/done", data={"item_id": item.item_id})
        ).status_code == 204
        assert "mark me" not in (await http.get("/")).text
        assert web.service.projection(item.item_id).state is ItemState.DONE

        assert (
            await http.post("/items/reactivate", data={"item_id": item.item_id})
        ).status_code == 204
        assert "mark me" in (await http.get("/")).text


@pytest.mark.anyio
async def test_priority_change(web: Harness) -> None:
    item = web.service.add_manual_item("triage me")
    async with client(web) as http:
        assert (
            await http.post(
                "/items/priority", data={"item_id": item.item_id, "priority": "high"}
            )
        ).status_code == 204
        assert web.service.projection(item.item_id).priority == "high"
        assert "High" in (await http.get("/?group=repository")).text
        bad = await http.post(
            "/items/priority", data={"item_id": item.item_id, "priority": "urgent"}
        )
        assert bad.status_code == 400


@pytest.mark.anyio
async def test_snooze_by_preset_and_by_explicit_time(web: Harness) -> None:
    item = web.service.add_manual_item("later")
    other = web.service.add_manual_item("much later")
    async with client(web) as http:
        assert (
            await http.post(
                "/items/snooze", data={"item_id": item.item_id, "preset": "0"}
            )
        ).status_code == 204
        projection = web.service.projection(item.item_id)
        assert projection.state is ItemState.DONE
        assert projection.snooze is not None

        assert (
            await http.post(
                "/items/snooze",
                data={"item_id": other.item_id, "at": "2027-01-01T09:00"},
            )
        ).status_code == 204
        assert web.service.projection(other.item_id).snooze is not None

        assert (
            await http.post(
                "/items/snooze", data={"item_id": item.item_id, "preset": "99"}
            )
        ).status_code == 400
        # A snoozed item is done, and shows under the pending-wake filter.
        assert "later" in (await http.get("/?snooze=pending")).text


@pytest.mark.anyio
async def test_a_wake_time_in_the_past_is_refused(web: Harness) -> None:
    item = web.service.add_manual_item("later")
    async with client(web) as http:
        response = await http.post(
            "/items/snooze", data={"item_id": item.item_id, "at": "2020-01-01T09:00"}
        )
    assert response.status_code == 400
    assert "future" in response.json()["error"]
    assert web.service.projection(item.item_id).snooze is None
    assert web.service.projection(item.item_id).state is ItemState.ACTIVE


@pytest.mark.anyio
async def test_a_done_item_can_still_be_snoozed(web: Harness) -> None:
    """Suppression until the time, then a re-evaluation — useful on a done item
    that keeps coming back, so the split button renders there too."""
    item = web.service.add_manual_item("done but noisy")
    web.service.mark_done(item.item_id)
    async with client(web) as http:
        assert (
            await http.post(
                "/items/snooze", data={"item_id": item.item_id, "preset": "0"}
            )
        ).status_code == 204
    projection = web.service.projection(item.item_id)
    assert projection.state is ItemState.DONE
    assert projection.snooze is not None


@pytest.mark.anyio
async def test_actions_on_an_unknown_item_are_404(web: Harness) -> None:
    async with client(web) as http:
        assert (await http.post("/items/done", data={"item_id": "todo:nope"})).status_code == 404
        assert (await http.get("/items/history", params={"id": "todo:nope"})).status_code == 404
        assert (await http.get("/items/modal", params={"id": "todo:nope"})).status_code == 404
        assert (
            await http.post("/items/remind", data={"item_id": "todo:nope", "preset": "0"})
        ).status_code == 404
        assert (
            await http.post("/items/remind/cancel", data={"item_id": "todo:nope"})
        ).status_code == 404


# --- remind me ----------------------------------------------------------------


class Clock:
    """A hand-wound clock, so a reminder can be made due without waiting."""

    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at

    def advance(self, **offset: float) -> None:
        self.at += timedelta(**offset)


def wound(tmp_path: Path) -> tuple[Harness, Clock]:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_WITH_COMMENTS, encoding="utf-8")
    config = Config.load(path)
    clock = Clock(datetime(2027, 3, 2, 9, 0, tzinfo=timezone.utc))
    service = Service(Store(tmp_path / "data.db"), config, Bus(), clock)
    return (
        Harness(app=create_app(service), service=service, config=config, path=path),
        clock,
    )


def local_form_time(moment: datetime) -> str:
    """What a `datetime-local` input would post for this instant."""
    return moment.astimezone(local_timezone()).strftime("%Y-%m-%dT%H:%M")


def done_item(harness: Harness, text: str) -> str:
    item = harness.service.add_manual_item(text)
    harness.service.mark_done(item.item_id)
    return item.item_id


@pytest.mark.anyio
async def test_a_reminder_by_preset_fires_the_item_back_onto_the_list(
    tmp_path: Path,
) -> None:
    web, clock = wound(tmp_path)
    item_id = done_item(web, "come back to this")

    async with client(web) as http:
        assert (
            await http.post(
                "/items/remind", data={"item_id": item_id, "preset": "0"}
            )
        ).status_code == 204

    pending = web.service.projection(item_id)
    assert pending.state is ItemState.DONE
    assert pending.reminder is not None
    assert pending.reminder.wake_at == clock.at + timedelta(hours=4)
    # A reminder suppresses nothing; only the "also snooze" switch writes one.
    assert pending.snooze is None

    clock.advance(hours=5)
    fired = web.service.projection(item_id)
    assert fired.state is ItemState.ACTIVE
    assert AttentionReason.REMINDER in fired.reasons


@pytest.mark.anyio
async def test_a_reminder_at_an_explicit_time(tmp_path: Path) -> None:
    web, clock = wound(tmp_path)
    item_id = done_item(web, "just remind me")
    at = clock.at + timedelta(days=2)

    async with client(web) as http:
        assert (
            await http.post(
                "/items/remind", data={"item_id": item_id, "at": local_form_time(at)}
            )
        ).status_code == 204

    projection = web.service.projection(item_id)
    assert projection.reminder is not None
    assert projection.reminder.wake_at == at
    assert projection.reminder.also_snooze is False
    assert projection.snooze is None


@pytest.mark.anyio
async def test_also_snooze_writes_both_a_snooze_and_a_reminder(tmp_path: Path) -> None:
    """Quiet until the time, a guaranteed return at it."""
    web, clock = wound(tmp_path)
    item_id = done_item(web, "quiet until then")
    at = clock.at + timedelta(days=3)

    async with client(web) as http:
        assert (
            await http.post(
                "/items/remind",
                data={
                    "item_id": item_id,
                    "at": local_form_time(at),
                    "also_snooze": "1",
                },
            )
        ).status_code == 204

    both = web.service.projection(item_id)
    assert both.reminder is not None and both.reminder.also_snooze is True
    assert both.snooze is not None
    assert both.snooze.wake_at == both.reminder.wake_at == at

    clock.advance(days=4)
    returned = web.service.projection(item_id)
    assert returned.state is ItemState.ACTIVE
    assert AttentionReason.REMINDER in returned.reasons


@pytest.mark.anyio
async def test_a_reminder_time_in_the_past_is_refused(web: Harness) -> None:
    item_id = done_item(web, "not backwards")
    async with client(web) as http:
        response = await http.post(
            "/items/remind", data={"item_id": item_id, "at": "2020-01-01T09:00"}
        )
        assert response.status_code == 400
        assert "future" in response.json()["error"]

        assert (
            await http.post("/items/remind", data={"item_id": item_id, "preset": "99"})
        ).status_code == 400
        assert (
            await http.post("/items/remind", data={"item_id": item_id})
        ).status_code == 400
    assert web.service.projection(item_id).reminder is None


@pytest.mark.anyio
async def test_cancelling_a_reminder_leaves_a_snooze_it_was_set_with(
    tmp_path: Path,
) -> None:
    """Only the reminder is called off; the suppression I asked for separately
    stands."""
    web, clock = wound(tmp_path)
    item_id = done_item(web, "cancel just the return")

    async with client(web) as http:
        await http.post(
            "/items/remind",
            data={"item_id": item_id, "preset": "0", "also_snooze": "1"},
        )
        assert (
            await http.post("/items/remind/cancel", data={"item_id": item_id})
        ).status_code == 204

    cancelled = web.service.projection(item_id)
    assert cancelled.reminder is None
    assert cancelled.snooze is not None

    clock.advance(hours=5)
    assert web.service.projection(item_id).state is ItemState.DONE


@pytest.mark.anyio
async def test_setting_or_cancelling_a_reminder_pokes_the_timer(web: Harness) -> None:
    """A reminder nearer than the pending wake is missed unless the timer re-arms."""
    item_id = done_item(web, "poke the timer")
    async with client(web) as http:
        web.app.state.snooze_poke.clear()
        await http.post("/items/remind", data={"item_id": item_id, "preset": "0"})
        assert web.app.state.snooze_poke.is_set()

        web.app.state.snooze_poke.clear()
        await http.post("/items/remind/cancel", data={"item_id": item_id})
        assert web.app.state.snooze_poke.is_set()


@pytest.mark.anyio
async def test_the_reminder_reason_is_a_filter_value(tmp_path: Path) -> None:
    web, clock = wound(tmp_path)
    item_id = done_item(web, "bell rang here")
    web.service.add_manual_item("nothing scheduled")

    async with client(web) as http:
        await http.post("/items/remind", data={"item_id": item_id, "preset": "0"})
        offered = (await http.get("/")).text
        assert 'href="?reason=reminder"' in offered

        clock.advance(hours=5)
        selected = (await http.get("/?state=all&reason=reminder")).text

    assert "bell rang here" in selected
    assert "nothing scheduled" not in selected


@pytest.mark.anyio
async def test_the_reminder_axis_selects_pending_reminders_in_either_state(
    tmp_path: Path,
) -> None:
    """A reminder can be pending on an active item or on a done one, so the axis
    holds both and says nothing about state."""
    web, _ = wound(tmp_path)
    awake = web.service.add_manual_item("active, bell set").item_id
    asleep = done_item(web, "done, bell set")
    web.service.add_manual_item("active, no bell")
    done_item(web, "done, no bell")

    async with client(web) as http:
        for item_id in (awake, asleep):
            posted = await http.post(
                "/items/remind", data={"item_id": item_id, "preset": "0"}
            )
            assert posted.status_code == 204

        assert 'href="?reminder=pending"' in (await http.get("/")).text

        pending = (await http.get("/?state=all&reminder=pending")).text
        none = (await http.get("/?state=all&reminder=none")).text
        both = (await http.get("/?state=all&reminder=pending&reminder=none")).text

    assert "active, bell set" in pending
    assert "done, bell set" in pending
    assert "active, no bell" not in pending
    assert "done, no bell" not in pending

    assert "active, no bell" in none
    assert "done, no bell" in none
    assert "active, bell set" not in none
    assert "done, bell set" not in none

    # Both values are alternatives, so together they constrain nothing.
    for text in (
        "active, bell set",
        "done, bell set",
        "active, no bell",
        "done, no bell",
    ):
        assert text in both


@pytest.mark.anyio
async def test_the_reminder_axis_ands_with_state_and_snooze(tmp_path: Path) -> None:
    """Plain AND. It never implies done, and a done item holding a reminder with
    no pending wake is still plain done."""
    web, _ = wound(tmp_path)
    awake = web.service.add_manual_item("active with a bell").item_id
    asleep = done_item(web, "done with a bell")

    async with client(web) as http:
        for item_id in (awake, asleep):
            await http.post("/items/remind", data={"item_id": item_id, "preset": "0"})

        # State still narrows, so the axis did not override it.
        active_only = (await http.get("/?reminder=pending")).text
        assert "active with a bell" in active_only
        assert "done with a bell" not in active_only

        done_only = (await http.get("/?state=done&reminder=pending")).text
        assert "done with a bell" in done_only
        assert "active with a bell" not in done_only

        # A reminder is not a pending wake: the done one is plain done.
        plain = (await http.get("/?snooze=plain_done&reminder=pending")).text
        assert "done with a bell" in plain
        waking = (await http.get("/?snooze=pending&reminder=pending")).text
        assert "done with a bell" not in waking


@pytest.mark.anyio
async def test_the_reminder_axis_reaches_the_stream(tmp_path: Path) -> None:
    """Each connection carries its own filters, so the axis decides the match flag."""
    from starlette.datastructures import QueryParams

    from oss_dashboard.web.sse import item_message
    from oss_dashboard.web.templating import build_templates
    from oss_dashboard.web.urlstate import parse_view

    web, _ = wound(tmp_path)
    item = web.service.add_manual_item("watched by two connections")
    templates = build_templates()
    pending = parse_view(QueryParams("reminder=pending"))
    none = parse_view(QueryParams("reminder=none"))
    now = web.service.now()

    assert not item_message(templates, web.service, item, pending, now)["match"]
    assert item_message(templates, web.service, item, none, now)["match"]

    async with client(web) as http:
        await http.post(
            "/items/remind", data={"item_id": item.item_id, "preset": "0"}
        )
    with_bell = web.service.projection(item.item_id)

    assert item_message(templates, web.service, with_bell, pending, now)["match"]
    assert not item_message(templates, web.service, with_bell, none, now)["match"]


@pytest.mark.anyio
async def test_watched_activity_is_a_pill_and_a_filter_value(web: Harness) -> None:
    item = ItemIdentity.for_github("gfx-rs", "wgpu", 596, ItemType.PR)
    now = utcnow()
    web.service.record_observed(
        item,
        [
            Event(
                item_id=item.item_id,
                kind=EventKind.ITEM_CREATED,
                occurred_at=now - timedelta(days=3),
                natural_key="watched:created",
                actor="alice",
                payload={"title": "strangers are talking"},
            ),
            Event(
                item_id=item.item_id,
                kind=EventKind.COMMENT,
                occurred_at=now - timedelta(days=1),
                natural_key="watched:comment",
                actor="bob",
            ),
        ],
        now=now,
    )
    web.service.add_manual_item("nobody said anything here")

    async with client(web) as http:
        page = (await http.get("/")).text
        selected = rendered_list((await http.get("/?reason=watched_activity")).text)

    assert ">watched activity</span>" in rendered_list(page)
    # Offered on the reason axis, not just rendered on the row.
    assert 'href="?reason=watched_activity"' in page
    assert "strangers are talking" in selected
    assert "nobody said anything here" not in selected


def _menu(rows: str, mode: str) -> str:
    """The one menu of that mode, from the opening marker to the end of the row."""
    start = rows.index(f'data-menu="{mode}"')
    return rows[start : rows.index("</details>", start)]


@pytest.mark.anyio
async def test_every_row_offers_snooze_and_remind_me(web: Harness) -> None:
    """Both buttons are on every item, done and active alike, and both menus
    select a time before either of their two buttons applies it."""
    done_item(web, "filed away")
    web.service.add_manual_item("still going")
    async with client(web) as http:
        rows = rendered_list((await http.get("/?state=all")).text)

    assert rows.count('aria-label="Snooze"') == 2
    assert rows.count('aria-label="Remind me"') == 2

    snooze = _menu(rows, "snooze")
    assert 'data-action="pick-preset" data-preset="0"' in snooze
    assert "data-pick-at" in snooze
    assert 'data-apply data-action="snooze" disabled' in snooze
    assert 'data-apply data-action="both" disabled' in snooze
    assert "Also remind" in snooze

    remind = _menu(rows, "remind")
    assert 'data-action="pick-preset" data-preset="0"' in remind
    assert 'data-apply data-action="remind" disabled' in remind
    assert 'data-apply data-action="both" disabled' in remind
    assert "Also snooze" in remind
    # Nothing to cancel until something is pending.
    assert 'data-action="cancel-reminder"' not in rows


@pytest.mark.anyio
async def test_a_pending_reminder_shows_as_a_pill_and_offers_cancel(
    tmp_path: Path,
) -> None:
    web, _ = wound(tmp_path)
    item_id = done_item(web, "pill me")

    async with client(web) as http:
        await http.post("/items/remind", data={"item_id": item_id, "preset": "0"})
        rows = rendered_list((await http.get("/?state=done")).text)
        modal = (await http.get("/items/modal", params={"id": item_id})).text

    assert '<span class="reason reminder">reminder ' in rows
    assert 'data-action="cancel-reminder"' in rows
    # The modal carries both menus, and the other actions it always had.
    assert 'data-menu="snooze"' in modal
    assert 'data-menu="remind"' in modal
    assert 'data-action="cancel-reminder"' in modal
    assert 'data-action="dismiss"' in modal


@pytest.mark.anyio
async def test_the_modal_keeps_priority_and_done_beside_the_two_menus(
    web: Harness,
) -> None:
    item = web.service.add_manual_item("still mine to do")
    async with client(web) as http:
        modal = (await http.get("/items/modal", params={"id": item.item_id})).text

    assert 'data-menu="snooze"' in modal
    assert 'data-menu="remind"' in modal
    assert 'data-action="priority"' in modal
    assert 'data-action="done"' in modal


def test_the_menus_select_a_time_before_a_button_applies_it() -> None:
    js = _app_js()
    assert "function pickPreset(" in js
    assert "post('/items/snooze', fields)" in js
    assert "post('/items/remind', fields)" in js
    assert "post('/items/remind/cancel'" in js
    # The combined button is one action in both menus: the pair, at one instant.
    assert "case 'both':" in js
    assert "also_snooze: '1'" in js
    # Neither button is live until a preset or an explicit time is picked.
    assert "function armApply(" in js
    assert "button.disabled = !ready" in js


@pytest.mark.anyio
async def test_history_and_item_modal_fragments(web: Harness) -> None:
    item = web.service.add_manual_item("audit scope")
    web.service.set_priority(item.item_id, "high")
    web.service.mark_done(item.item_id)

    async with client(web) as http:
        history = await http.get("/items/history", params={"id": item.item_id})
        assert history.status_code == 200
        assert "Added to the list by hand" in history.text
        assert "Priority set to High" in history.text
        assert "Marked done" in history.text

        modal = await http.get("/items/modal", params={"id": item.item_id})
        assert modal.status_code == 200
        assert 'data-action="dismiss"' in modal.text
        assert 'data-action="reactivate"' in modal.text
        # The priority dropdown stays on a done item: choosing a level
        # reactivates at it.
        assert 'data-action="priority"' in modal.text


@pytest.mark.anyio
async def test_the_modal_omits_the_waiting_phrase_when_no_clock_runs(
    web: Harness,
) -> None:
    """Same as a row: no clock means no clock, not "waiting —"."""
    pending = web.service.add_manual_item("someone is on the hook")
    settled = web.service.add_manual_item("nobody is on the hook")
    web.service.mark_done(settled.item_id)

    async with client(web) as http:
        done = (await http.get("/items/modal", params={"id": settled.item_id})).text
        active = (await http.get("/items/modal", params={"id": pending.item_id})).text

    assert "waiting" not in done
    assert "—" not in done
    assert "· waiting " in active


@pytest.mark.anyio
async def test_the_row_offers_every_priority_at_once(web: Harness) -> None:
    """A menu, not a cycle: with grouping on, cycling moves the row out from
    under the pointer before the second click lands."""
    levels = web.config.priority_scheme.levels

    web.service.add_manual_item("pick a priority")
    async with client(web) as http:
        rows = rendered_list((await http.get("/")).text)

    for level in levels:
        assert f'data-action="priority" data-priority="{level.id}"' in rows
    assert rows.count('data-action="priority"') == len(levels)
    # The one it is on now is ticked, so the menu says where you are.
    assert (
        '<button type="button" class="mi on" data-action="priority" '
        'data-priority="triage"'
    ) in rows


@pytest.mark.anyio
async def test_a_row_with_no_waiting_clock_renders_nothing_in_its_place(
    web: Harness,
) -> None:
    """Not a dash: a done item has no clock, so the slot is empty."""
    web.service.add_manual_item("someone is waiting")
    done = web.service.add_manual_item("nothing is waiting")
    web.service.mark_done(done.item_id)

    async with client(web) as http:
        active = rendered_list((await http.get("/")).text)
        archive = rendered_list((await http.get("/?state=done")).text)

    assert "someone is waiting" in active and 'class="wait' in active
    assert "nothing is waiting" in archive
    assert 'class="wait' not in archive


# --- refresh ------------------------------------------------------------------


@pytest.mark.anyio
async def test_refresh_reports_unavailable_without_an_integration(web: Harness) -> None:
    async with client(web) as http:
        response = await http.post("/refresh")
    assert response.status_code == 503
    assert response.json()["status"] == "unavailable"


@pytest.mark.anyio
async def test_refresh_starts_once_and_refuses_a_second(tmp_path: Path) -> None:
    config = Config.defaults(tmp_path / "config.toml")
    service = Service(Store(tmp_path / "data.db"), config, Bus())
    gate = asyncio.Event()
    calls = 0

    async def refresh_fn(collector=None) -> None:
        nonlocal calls
        calls += 1
        await gate.wait()

    app = create_app(service, refresh_fn=refresh_fn)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://dash"
    ) as http:
        first = await http.post("/refresh")
        assert first.json()["status"] == "started"
        second = await http.post("/refresh")
        assert second.status_code == 409
        assert second.json()["status"] == "already_running"
        gate.set()
        await asyncio.sleep(0)
        await app.state.refresh_task
        assert (await http.post("/refresh")).json()["status"] == "started"
        await app.state.refresh_task
    assert calls == 2


# --- settings -----------------------------------------------------------------


@pytest.mark.anyio
async def test_theme_write_preserves_comments_and_unknown_keys(web: Harness) -> None:
    async with client(web) as http:
        response = await http.post("/settings/theme", data={"theme": "dark"})
    assert response.status_code == 303

    written = web.path.read_text(encoding="utf-8")
    assert "# Kept by hand. This comment must survive every settings write." in written
    assert "# trailing comment" in written
    assert "[unknown_section]" in written
    assert "keep_me = true" in written
    assert 'theme = "dark"' in written
    assert Config.load(web.path).theme.value == "dark"


@pytest.mark.anyio
async def test_a_write_that_failed_leaves_the_app_on_what_the_file_holds(
    web: Harness,
) -> None:
    """The file is the settings. A write that could not land drops the edit
    rather than serving a value only this process believes in."""
    web.path.chmod(0o444)
    try:
        async with client(web) as http:
            response = await http.post("/settings/theme", data={"theme": "dark"})
            assert response.status_code == 303
            assert "error=" in response.headers["location"]

            page = (await http.get("/settings")).text
            assert 'value="dark" checked' not in page
            assert 'value="system" checked' in page
            assert "data-theme" not in (await http.get("/")).text
    finally:
        web.path.chmod(0o644)

    assert web.service.config.theme.value == "system"
    assert 'theme = "system"' in web.path.read_text(encoding="utf-8")


@pytest.mark.anyio
async def test_theme_reaches_the_rendered_page(web: Harness) -> None:
    async with client(web) as http:
        assert 'data-theme' not in (await http.get("/")).text
        await http.post("/settings/theme", data={"theme": "light"})
        assert 'data-theme="light"' in (await http.get("/")).text


@pytest.mark.anyio
async def test_repository_table_edits(web: Harness) -> None:
    async with client(web) as http:
        await http.post(
            "/settings/repositories/add",
            data={"full_name": "bevyengine/bevy", "kind": "shared"},
        )
        assert any(
            repo.full_name == "bevyengine/bevy" for repo in Config.load(web.path).repositories
        )

        await http.post(
            "/settings/repositories/kind",
            data={"full_name": "bevyengine/bevy", "kind": "exclusive"},
        )
        reloaded = Config.load(web.path)
        assert reloaded.find_repository("bevyengine", "bevy").kind is RepoKind.EXCLUSIVE

        await http.post(
            "/settings/repositories/default", data={"full_name": "connorf/solo"}
        )
        assert Config.load(web.path).default_repository.full_name == "connorf/solo"

        await http.post(
            "/settings/repositories/remove", data={"full_name": "bevyengine/bevy"}
        )
        assert Config.load(web.path).find_repository("bevyengine", "bevy") is None
        # Still a comment-preserving round trip after four writes.
        assert "[unknown_section]" in web.path.read_text(encoding="utf-8")


@pytest.mark.anyio
async def test_removing_the_default_repository_promotes_another(web: Harness) -> None:
    async with client(web) as http:
        page = (
            await http.post(
                "/settings/repositories/remove",
                data={"full_name": "gfx-rs/wgpu"},
                follow_redirects=True,
            )
        ).text
    written = Config.load(web.path)
    assert written.find_repository("gfx-rs", "wgpu") is None
    assert written.default_repository.full_name == "connorf/solo"
    assert written.validate() == []
    # Visible in the table straight away, not just in the file.
    assert '<button class="btn primary" type="submit">default</button>' in page
    assert ">make default<" not in page


@pytest.mark.anyio
async def test_the_first_repository_added_becomes_the_default(
    tmp_path: Path,
) -> None:
    """With the box unticked and nothing else configured: one repo is the
    default, or a bare `#2345` resolves against nothing and the app is stuck."""
    path = tmp_path / "config.toml"
    path.write_text("# mine\nschema_version = 1\n", encoding="utf-8")
    config = Config.load(path)
    service = Service(Store(tmp_path / "data.db"), config, Bus())
    bare = Harness(app=create_app(service), service=service, config=config, path=path)

    async with client(bare) as http:
        await http.post(
            "/settings/repositories/add",
            data={"full_name": "gfx-rs/wgpu", "kind": "shared"},
        )

    written = Config.load(path)
    assert written.default_repository is not None
    assert written.default_repository.full_name == "gfx-rs/wgpu"
    assert written.validate() == []
    assert "# mine" in path.read_text(encoding="utf-8")


@pytest.mark.anyio
async def test_the_add_repository_kind_starts_on_exclusive(web: Harness) -> None:
    async with client(web) as http:
        form = add_repository_form((await http.get("/settings")).text)
    assert '<option value="exclusive" selected>exclusive</option>' in form
    assert '<option value="shared">shared</option>' in form


@pytest.mark.anyio
async def test_the_add_repository_kind_survives_the_add(web: Harness) -> None:
    """Adding a run of shared repos should not mean re-picking every time."""
    async with client(web) as http:
        added = await http.post(
            "/settings/repositories/add",
            data={"full_name": "bevyengine/bevy", "kind": "shared"},
        )
        assert added.headers["location"] == "/settings?add_kind=shared"
        form = add_repository_form((await http.get(added.headers["location"])).text)

    assert '<option value="shared" selected>shared</option>' in form
    assert Config.load(web.path).find_repository("bevyengine", "bevy").kind is (
        RepoKind.SHARED
    )


@pytest.mark.anyio
async def test_a_derived_kind_cannot_be_carried_into_the_picker(
    web: Harness,
) -> None:
    """External and TODO are derived; the picker falls back rather than offering
    a kind nobody may choose. `n/a` is what TODO used to be called, and is now
    just another unknown value."""
    async with client(web) as http:
        for raw in ("external", "todo", "n/a", "nonsense", ""):
            form = add_repository_form(
                (await http.get(f"/settings?add_kind={raw}")).text
            )
            assert '<option value="exclusive" selected>' in form


@pytest.mark.anyio
async def test_a_kind_carried_back_by_a_failed_add_is_kept(web: Harness) -> None:
    async with client(web) as http:
        failed = await http.post(
            "/settings/repositories/add", data={"full_name": "bevy", "kind": "shared"}
        )
    assert "add_kind=shared" in failed.headers["location"]
    assert "error=" in failed.headers["location"]


@pytest.mark.anyio
async def test_the_repository_kind_select_saves_itself(web: Harness) -> None:
    """The select posts on change; the button behind it is the no-JS way in."""
    async with client(web) as http:
        page = (await http.get("/settings")).text
    assert '<select name="kind" data-submit-on-change>' in page
    assert '<button class="btn nojs" type="submit">Set</button>' in page
    js = _app_js()
    assert "[data-submit-on-change]" in js
    assert "select.form.requestSubmit()" in js
    assert ".js .nojs { display:none; }" in _app_css()


@pytest.mark.anyio
async def test_adding_a_repository_fetches_nothing(web: Harness) -> None:
    async with client(web) as http:
        await http.post(
            "/settings/repositories/add",
            data={"full_name": "bevyengine/bevy", "kind": "exclusive"},
        )
    assert web.service.store.event_count() == 0
    assert web.service.store.item_count() == 0


# --- the repository existence check -------------------------------------------


@dataclass
class RepoCheckOutcome:
    """Stands in for `RepoCheckResult`, which this package knows nothing about."""

    exists: bool = False
    not_found: bool = False
    unreachable: bool = False
    name_with_owner: str | None = None
    error: str | None = None


def with_repo_check(tmp_path: Path, outcome: object) -> tuple[Harness, list]:
    """A harness whose add-repository route checks, and the pairs it was asked."""
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_WITH_COMMENTS, encoding="utf-8")
    config = Config.load(path)
    service = Service(Store(tmp_path / "data.db"), config, Bus())
    calls: list = []

    async def check_repo_fn(owner: str, name: str):
        calls.append((owner, name))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return (
        Harness(
            app=create_app(service, check_repo_fn=check_repo_fn),
            service=service,
            config=config,
            path=path,
        ),
        calls,
    )


@pytest.mark.anyio
async def test_a_repository_github_has_never_heard_of_is_rejected(
    tmp_path: Path,
) -> None:
    web, calls = with_repo_check(tmp_path, RepoCheckOutcome(not_found=True))
    async with client(web) as http:
        refused = await http.post(
            "/settings/repositories/add",
            data={"full_name": "bevyengine/bevvy", "kind": "shared"},
        )
        page = (await http.get(refused.headers["location"])).text
        form = add_repository_form(page)

    assert calls == [("bevyengine", "bevvy")]
    assert Config.load(web.path).find_repository("bevyengine", "bevvy") is None
    assert "bevyengine/bevvy not found on GitHub" in page
    assert 'id="repo-error"' in page
    # The form comes back as it was left: the name typed and the kind chosen.
    assert 'value="bevyengine/bevvy"' in form
    assert '<option value="shared" selected>shared</option>' in form


@pytest.mark.anyio
async def test_a_repository_that_exists_is_stored_as_github_spells_it(
    tmp_path: Path,
) -> None:
    web, calls = with_repo_check(
        tmp_path, RepoCheckOutcome(exists=True, name_with_owner="bevyengine/bevy")
    )
    async with client(web) as http:
        added = await http.post(
            "/settings/repositories/add",
            data={"full_name": "BevyEngine/Bevy", "kind": "exclusive"},
        )
        page = (await http.get(added.headers["location"])).text

    assert calls == [("BevyEngine", "Bevy")]
    written = web.path.read_text(encoding="utf-8")
    assert 'owner = "bevyengine"' in written
    assert 'name = "bevy"' in written
    assert "BevyEngine" not in written
    assert 'id="repo-warning"' not in page
    assert 'id="repo-error"' not in page


@pytest.mark.anyio
async def test_an_unreachable_check_adds_the_repository_with_a_warning(
    tmp_path: Path,
) -> None:
    """A repository is not missing just because the network is."""
    web, _ = with_repo_check(
        tmp_path, RepoCheckOutcome(unreachable=True, error="no gh token")
    )
    async with client(web) as http:
        added = await http.post(
            "/settings/repositories/add",
            data={"full_name": "bevyengine/bevy", "kind": "shared"},
        )
        page = (await http.get(added.headers["location"])).text

    assert Config.load(web.path).find_repository("bevyengine", "bevy") is not None
    assert 'id="repo-warning"' in page
    assert "could not verify bevyengine/bevy: no gh token — added unverified" in page


@pytest.mark.anyio
async def test_a_checker_that_falls_over_still_adds_the_repository(
    tmp_path: Path,
) -> None:
    web, _ = with_repo_check(tmp_path, RuntimeError("the network fell over"))
    async with client(web) as http:
        added = await http.post(
            "/settings/repositories/add",
            data={"full_name": "bevyengine/bevy", "kind": "shared"},
        )
        page = (await http.get(added.headers["location"])).text

    assert Config.load(web.path).find_repository("bevyengine", "bevy") is not None
    assert "the network fell over" in page
    assert "added unverified" in page


@pytest.mark.anyio
async def test_without_a_checker_a_repository_is_added_unremarked(
    web: Harness,
) -> None:
    """Tests and offline builds: accept, and no warning noise."""
    async with client(web) as http:
        added = await http.post(
            "/settings/repositories/add",
            data={"full_name": "bevyengine/bevy", "kind": "shared"},
        )
        assert added.headers["location"] == "/settings?add_kind=shared"
        page = (await http.get(added.headers["location"])).text

    assert Config.load(web.path).find_repository("bevyengine", "bevy") is not None
    assert 'id="repo-warning"' not in page


@pytest.mark.anyio
async def test_the_make_default_tick_survives_a_rejected_add(tmp_path: Path) -> None:
    """The form comes back as it was left, the tick included."""
    web, _ = with_repo_check(tmp_path, RepoCheckOutcome(not_found=True))
    async with client(web) as http:
        refused = await http.post(
            "/settings/repositories/add",
            data={
                "full_name": "bevyengine/bevvy",
                "kind": "shared",
                "make_default": "1",
            },
        )
        assert "add_default=1" in refused.headers["location"]
        form = add_repository_form((await http.get(refused.headers["location"])).text)
    assert 'name="make_default" value="1" checked' in form


@pytest.mark.anyio
async def test_a_make_default_left_unticked_comes_back_unticked(web: Harness) -> None:
    async with client(web) as http:
        refused = await http.post(
            "/settings/repositories/add", data={"full_name": "bevy", "kind": "shared"}
        )
        assert "add_default" not in refused.headers["location"]
        form = add_repository_form((await http.get(refused.headers["location"])).text)
    assert "checked" not in form


@pytest.mark.anyio
async def test_changing_a_repository_kind_leaves_the_add_picker_alone(
    web: Harness,
) -> None:
    """The kind rows share the page with the add form; changing one must not
    quietly reset the other."""
    async with client(web) as http:
        page = (await http.get("/settings?add_kind=shared")).text
        assert '<input type="hidden" name="add_kind" value="shared">' in page
        changed = await http.post(
            "/settings/repositories/kind",
            data={"full_name": "gfx-rs/wgpu", "kind": "shared", "add_kind": "shared"},
        )
        assert "add_kind=shared" in changed.headers["location"]
        form = add_repository_form((await http.get(changed.headers["location"])).text)
    assert '<option value="shared" selected>shared</option>' in form


@pytest.mark.anyio
async def test_removing_a_repository_leaves_the_add_picker_alone(
    web: Harness,
) -> None:
    """The remove row shares the page with the add form; removing a repo must
    not quietly reset the picker."""
    async with client(web) as http:
        page = (await http.get("/settings?add_kind=shared")).text
        assert '<input type="hidden" name="add_kind" value="shared">' in page
        changed = await http.post(
            "/settings/repositories/remove",
            data={"full_name": "connorf/solo", "add_kind": "shared"},
        )
        assert "add_kind=shared" in changed.headers["location"]
        form = add_repository_form((await http.get(changed.headers["location"])).text)
    assert '<option value="shared" selected>shared</option>' in form


@pytest.mark.anyio
async def test_making_a_repository_default_leaves_the_add_picker_alone(
    web: Harness,
) -> None:
    """The make-default row shares the page with the add form; making a repo
    default must not quietly reset the picker."""
    async with client(web) as http:
        page = (await http.get("/settings?add_kind=shared")).text
        assert '<input type="hidden" name="add_kind" value="shared">' in page
        changed = await http.post(
            "/settings/repositories/default",
            data={"full_name": "connorf/solo", "add_kind": "shared"},
        )
        assert "add_kind=shared" in changed.headers["location"]
        form = add_repository_form((await http.get(changed.headers["location"])).text)
    assert '<option value="shared" selected>shared</option>' in form


@pytest.mark.anyio
async def test_making_a_repository_exclusive_sweeps_its_tracked_items_over_sse(
    web: Harness,
) -> None:
    """The settings route, `_persist`, `reload_config`, `reconcile_repo_kinds`
    and the bus, end to end: a done item in a repo that just went exclusive
    arrives back on the list carrying the sweep."""
    from oss_dashboard.service import TOPIC_ITEM
    from oss_dashboard.web.sse import item_message
    from oss_dashboard.web.urlstate import parse_view
    from starlette.datastructures import QueryParams

    ref = route("gfx-rs/wgpu#7412", web.config)
    assert isinstance(ref, GitHubRef)
    item = web.service.add_github_item(ref)
    web.service.mark_done(item.item_id)
    assert web.service.projection(item.item_id).state is ItemState.DONE

    subscription = web.service.bus.subscribe([TOPIC_ITEM])
    async with client(web) as http:
        response = await http.post(
            "/settings/repositories/kind",
            data={"full_name": "gfx-rs/wgpu", "kind": "exclusive"},
        )
    assert response.status_code == 303

    published = []
    while not subscription._queue.empty():
        published.append(await anext(subscription))
    subscription.close()

    swept = next(m.payload for m in published if m.payload.item_id == item.item_id)
    assert swept.state is ItemState.ACTIVE
    assert AttentionReason.EXCLUSIVE_SWEEP in swept.reasons

    payload = item_message(
        web.app.state.templates,
        web.service,
        swept,
        parse_view(QueryParams("")),
        web.service.now(),
    )
    assert payload["match"] is True
    assert "exclusive sweep" in payload["html"]


@pytest.mark.anyio
async def test_snooze_preset_editor_reorders_renames_and_removes(web: Harness) -> None:
    async with client(web) as http:
        await http.post(
            "/settings/snooze",
            data={
                "count": "3",
                "default_wake_time": "08:30",
                # Reorder: the named day comes first.
                "p0_order": "2",
                "p0_label": "Tomorrow morning",
                "p0_kind": "offset",
                "p0_amount": "1",
                "p0_unit": "days",
                "p1_order": "9",
                "p1_label": "dropped",
                "p1_kind": "offset",
                "p1_amount": "3",
                "p1_unit": "days",
                "p1_remove": "1",
                "p2_order": "1",
                "p2_label": "Next Friday",
                "p2_kind": "named_day",
                "p2_weekday": "friday",
                "p2_time": "11:00",
            },
        )
    reloaded = Config.load(web.path)
    labels = [preset.label for preset in reloaded.snooze_presets]
    assert labels == ["Next Friday", "Tomorrow morning"]
    assert reloaded.default_wake_time.strftime("%H:%M") == "08:30"
    assert reloaded.snooze_presets[0].at_time.strftime("%H:%M") == "11:00"
    assert "[unknown_section]" in web.path.read_text(encoding="utf-8")


# --- priority levels ----------------------------------------------------------


@pytest.mark.anyio
async def test_the_settings_screen_edits_names_colours_default_and_bot(
    web: Harness,
) -> None:
    async with client(web) as http:
        response = await http.post(
            "/settings/priorities",
            data={
                "name_triage": "Inbox",
                "color_triage": "#0969da",
                "name_high": "High",
                "color_high": "#cf222e",
                "name_medium": "Medium",
                "color_medium": "#bc4c00",
                "name_low": "Robots",
                "color_low": "#6e7781",
                "default": "high",
                "bot": "low",
                "bot_logins": "dependabot, renovate",
            },
        )
        assert response.status_code == 303

    reloaded = Config.load(web.path)
    assert reloaded.priority_scheme.label("triage") == "Inbox"
    assert reloaded.default_priority_id == "high"
    assert reloaded.bot_priority_id == "low"
    assert reloaded.bot_logins == ("dependabot", "renovate")
    # Identifiers are untouched, which is what makes the rename reach the log.
    assert [level.id for level in reloaded.priority_levels] == [
        "triage",
        "high",
        "medium",
        "low",
    ]
    assert "# Kept by hand." in web.path.read_text(encoding="utf-8")


@pytest.mark.anyio
async def test_renaming_a_level_renames_it_everywhere_including_past_items(
    web: Harness,
) -> None:
    """The event stores the identifier, so a rename needs nothing rewritten: the
    row, the menu and the history line all read the new name at once."""
    item = web.service.add_manual_item("something")
    web.service.set_priority(item.item_id, "high")

    async with client(web) as http:
        await http.post(
            "/settings/priorities",
            data={
                "name_triage": "Triage",
                "name_high": "Urgent",
                "name_medium": "Medium",
                "name_low": "Low",
                "default": "triage",
                "bot": "",
                "bot_logins": "",
            },
        )
        rows = rendered_list((await http.get("/")).text)
        history = await http.get("/items/history", params={"id": item.item_id})

    assert "Urgent" in rows
    assert ">High<" not in rows
    assert "Priority set to Urgent" in history.text
    # Nothing in the log moved; only the name it is read under.
    stored = [
        event.payload.get("priority")
        for event in web.service.history(item.item_id)
        if event.kind.value == "tool.priority_changed"
    ]
    assert stored == ["high"]


@pytest.mark.anyio
async def test_the_pill_is_mixed_from_one_colour_against_the_theme(
    web: Harness,
) -> None:
    """The colour comes from the file, so it cannot be in the stylesheet without
    a build step. It arrives mixed against the theme tokens, never as a stored
    pair, so the pill follows light and dark on its own."""
    web.config.set_priority_levels([PriorityLevel("triage", "Triage", "#123456")])
    web.service.add_manual_item("colour me")
    async with client(web) as http:
        rows = rendered_list((await http.get("/")).text)

    assert "color:color-mix(in srgb,#123456 65%,var(--fg))" in rows
    assert "background:color-mix(in srgb,#123456 15%,var(--canvas))" in rows
    # Nothing writes a fixed light-theme background any more.
    assert "background:#" not in rows


@pytest.mark.anyio
async def test_a_hand_written_colour_survives_a_save_that_did_not_touch_it(
    web: Harness,
) -> None:
    """A colour input only speaks `#rrggbb`, so it would post black back."""
    web.config.set_priority_levels(
        [
            PriorityLevel("triage", "Triage", "var(--fgColor-accent)"),
            PriorityLevel("high", "High", "#cf222e"),
        ]
    )
    web.config.save()

    async with client(web) as http:
        page = (await http.get("/settings")).text
        assert 'type="text" name="color_triage" value="var(--fgColor-accent)"' in page
        assert 'type="color" name="color_high" value="#cf222e"' in page
        # The form posts back what the page put in the field.
        await http.post(
            "/settings/priorities",
            data={
                "name_triage": "Triage",
                "color_triage": "var(--fgColor-accent)",
                "default": "triage",
                "bot": "",
                "bot_logins": "",
            },
        )

    assert Config.load(web.path).priority_levels[0].color == "var(--fgColor-accent)"


@pytest.mark.anyio
async def test_a_colour_that_is_really_a_stylesheet_is_refused_on_save(
    web: Harness,
) -> None:
    """This lands in a `style` attribute. `;` and `url(` stop it being a colour."""
    async with client(web) as http:
        await http.post(
            "/settings/priorities",
            data={
                "name_triage": "Triage",
                "color_triage": "red;position:fixed;inset:0;z-index:9999",
                "name_high": "High",
                "name_medium": "Medium",
                "name_low": "Low",
                "default": "triage",
                "bot": "",
                "bot_logins": "",
            },
        )

    stored = Config.load(web.path).priority_levels[0]
    assert stored.color == "#0969da"  # the value that was already there


@pytest.mark.anyio
async def test_a_stored_colour_that_is_not_one_falls_back_at_render(
    web: Harness,
) -> None:
    """The file is hand-editable, so the render never trusts what it holds."""
    web.config.set_priority_levels(
        [PriorityLevel("triage", "Triage", "red;position:fixed;inset:0")]
    )
    web.service.add_manual_item("colour me")

    async with client(web) as http:
        rows = rendered_list((await http.get("/")).text)

    assert "position:fixed" not in rows
    assert "color:var(--muted);background:var(--subtle)" in rows


@pytest.mark.anyio
async def test_adding_moving_and_the_order_of_the_filter_menu(web: Harness) -> None:
    async with client(web) as http:
        await http.post(
            "/settings/priorities/add",
            data={"name": "Needs Release", "fg": "#111111", "bg": "#eeeeee"},
        )
        assert [lvl.id for lvl in Config.load(web.path).priority_levels] == [
            "triage",
            "high",
            "medium",
            "low",
            "needs-release",
        ]
        await http.post(
            "/settings/priorities/move",
            data={"id": "needs-release", "direction": "up"},
        )
        assert [lvl.id for lvl in Config.load(web.path).priority_levels] == [
            "triage",
            "high",
            "medium",
            "needs-release",
            "low",
        ]
        page = (await http.get("/")).text

    # The filter menu offers the levels in the configured order, not the order
    # they were added and not alphabetically.
    assert re.findall(r"\?priority=([a-z-]+)\"", page) == [
        "triage",
        "high",
        "medium",
        "needs-release",
        "low",
    ]


@pytest.mark.anyio
async def test_removing_a_level_asks_first_and_names_what_points_at_it(
    web: Harness,
) -> None:
    for text in ("one", "two"):
        item = web.service.add_manual_item(text)
        web.service.set_priority(item.item_id, "low")

    async with client(web) as http:
        confirm = await http.get(
            "/settings/priorities/confirm-remove", params={"id": "low"}
        )
        assert confirm.status_code == 200
        assert "Remove Low?" in confirm.text
        assert "2 items are on this level" in confirm.text
        assert "Triage" in confirm.text  # what they will read as
        assert 'action="/settings/priorities/remove"' in confirm.text
        # Asking is not doing.
        assert any(lvl.id == "low" for lvl in Config.load(web.path).priority_levels)

        missing = await http.get(
            "/settings/priorities/confirm-remove", params={"id": "nope"}
        )
        assert missing.status_code == 404

        removed = await http.post("/settings/priorities/remove", data={"id": "low"})
        assert removed.status_code == 303

    reloaded = Config.load(web.path)
    assert [lvl.id for lvl in reloaded.priority_levels] == ["triage", "high", "medium"]
    # Nothing was deleted: the items still name the level they were put on.
    assert all(
        projection.priority == "low"
        for projection in web.service.projections()
        if projection.text in ("one", "two")
    )


@pytest.mark.anyio
async def test_removing_the_default_names_the_level_that_takes_over(
    web: Harness,
) -> None:
    """The removed level is never where the items land, so it is never named."""
    web.config.set_default_priority("triage")
    item = web.service.add_manual_item("on the default")
    web.service.set_priority(item.item_id, "triage")

    async with client(web) as http:
        confirm = await http.get(
            "/settings/priorities/confirm-remove", params={"id": "triage"}
        )

    said = " ".join(confirm.text.split())
    assert "<strong>Triage</strong> is the default" in said
    assert "<strong>High</strong> becomes the default" in said
    # Where the items go, which is never the level being deleted.
    assert "show, sort and filter as <strong>High</strong>" in said


@pytest.mark.anyio
async def test_removing_the_bot_level_says_no_level_will_be_the_bot_level(
    web: Harness,
) -> None:
    web.config.set_bot_priority("low")

    async with client(web) as http:
        confirm = await http.get(
            "/settings/priorities/confirm-remove", params={"id": "low"}
        )
        other = await http.get(
            "/settings/priorities/confirm-remove", params={"id": "medium"}
        )

    assert "This is the bot level; no level will be the bot level." in confirm.text
    assert "bot level" not in other.text
    assert "is the default" not in other.text


@pytest.mark.anyio
async def test_an_unconfigured_level_is_refused_on_the_row_action(
    web: Harness,
) -> None:
    item = web.service.add_manual_item("x")
    async with client(web) as http:
        response = await http.post(
            "/items/priority", data={"item_id": item.item_id, "priority": "invented"}
        )
    assert response.status_code == 400
    assert web.service.projection(item.item_id).priority == "triage"


# --- collapsible groups -------------------------------------------------------


@pytest.mark.anyio
async def test_group_headers_are_collapse_controls_carrying_a_stable_key(
    web: Harness,
) -> None:
    web.service.add_manual_item("first")
    async with client(web) as http:
        page = (await http.get("/")).text
        by_repo = (await http.get("/?group=repository")).text

    rows = rendered_list(page)
    assert 'data-group-axis="priority"' in rows
    assert "<button class=\"group\" type=\"button\" data-group-toggle" in rows
    assert 'data-collapse-key="priority:triage"' in rows
    assert 'aria-expanded="true"' in rows
    # The count is in the header, so it shows whether or not the section is open.
    assert '<span class="count">1</span>' in rows

    # The axis is part of the key, so the same name on two axes is two sections.
    assert 'data-group-axis="repository"' in rendered_list(by_repo)
    assert 'data-collapse-key="repository:todo"' in rendered_list(by_repo)


@pytest.mark.anyio
async def test_the_collapse_state_lives_in_the_browser_not_the_url(
    web: Harness,
) -> None:
    """A bookmarked filter is only a filter, so nothing about collapsing is a
    query parameter; the browser keeps it under a key built from the axis."""
    js = _app_js()
    assert "localStorage.getItem(COLLAPSED_KEY)" in js
    assert "localStorage.setItem(COLLAPSED_KEY" in js
    assert "dataset.groupAxis" in js
    # A row arriving over SSE must land in a collapsed section without opening
    # it, and the section it creates must start in the remembered state.
    assert "applyCollapsed(section)" in js
    css = _app_css()
    # Qualified by `.list` so it outranks the narrow layout's `display` on
    # `.row`; without that a collapsed section shows its rows on a narrow list.
    assert ".list .grp.collapsed > .row { display:none; }" in css

    from oss_dashboard.web.urlstate import PARAM_NAMES

    assert not any("collapse" in name for name in PARAM_NAMES)


# --- SSE ----------------------------------------------------------------------


async def serve(app) -> AsyncIterator[int]:
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield port
    finally:
        server.should_exit = True
        await task


@pytest.mark.anyio
async def test_sse_delivers_a_rendered_row_and_refresh_progress(web: Harness) -> None:
    item = web.service.add_manual_item("stream me")
    frames: list[str] = []

    async def collect() -> None:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as http:
            async with http.stream("GET", "/events") as response:
                assert response.status_code == 200
                web.service.set_priority(item.item_id, "high")
                web.service.bus.publish(
                    _refresh_message("source_done", "notifications", 12)
                )
                buffer = ""
                async for chunk in response.aiter_text():
                    buffer += chunk
                    while "\r\n\r\n" in buffer or "\n\n" in buffer:
                        separator = "\r\n\r\n" if "\r\n\r\n" in buffer else "\n\n"
                        frame, buffer = buffer.split(separator, 1)
                        frames.append(frame)
                    if len(frames) >= 2:
                        return

    server = serve(web.app)
    port = await anext(server)
    try:
        await asyncio.wait_for(collect(), timeout=10)
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(server)

    item_frame = next(f for f in frames if "event: item" in f)
    assert "stream me" in item_frame
    assert '\\"match\\": true' in item_frame or '"match": true' in item_frame
    refresh_frame = next(f for f in frames if "event: refresh" in f)
    assert "notifications" in refresh_frame


def _refresh_message(kind: str, source: str, count: int):
    from oss_dashboard.bus import Message
    from oss_dashboard.service import TOPIC_REFRESH

    return Message(
        topic=TOPIC_REFRESH,
        payload={
            "type": kind,
            "source": source,
            "detail": f"{source} finished",
            "count": count,
            "rate_limit": {"remaining": 4812, "limit": 5000},
            "at": datetime.now(timezone.utc).isoformat(),
        },
    )


@pytest.mark.anyio
async def test_sse_closes_its_subscription_when_the_client_goes(web: Harness) -> None:
    server = serve(web.app)
    port = await anext(server)
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as http:
            async with http.stream("GET", "/events") as response:
                assert response.status_code == 200
                await asyncio.sleep(0.05)
                assert web.service.bus.subscriber_count == 1
        for _ in range(100):
            if web.service.bus.subscriber_count == 0:
                break
            await asyncio.sleep(0.05)
        assert web.service.bus.subscriber_count == 0
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(server)


@pytest.mark.anyio
async def test_nothing_subscribes_until_the_stream_is_read(web: Harness) -> None:
    """A response nobody iterates — a client that aborts during the handshake —
    must not leave a subscription filling a queue nobody drains."""
    from starlette.datastructures import QueryParams

    from oss_dashboard.web.sse import open_stream
    from oss_dashboard.web.templating import build_templates
    from oss_dashboard.web.urlstate import parse_view

    item = web.service.add_manual_item("stream me")
    view = parse_view(QueryParams(""))

    dropped = open_stream(build_templates(), web.service, web.service.bus, view)
    assert web.service.bus.subscriber_count == 0
    await dropped.aclose()
    assert web.service.bus.subscriber_count == 0

    stream = open_stream(build_templates(), web.service, web.service.bus, view)
    frame = asyncio.ensure_future(anext(stream))
    await asyncio.sleep(0.05)
    assert web.service.bus.subscriber_count == 1
    web.service.mark_done(item.item_id)
    assert (await frame)["event"] == "item"
    await stream.aclose()
    assert web.service.bus.subscriber_count == 0


@pytest.mark.anyio
async def test_an_overrun_connection_is_told_it_is_stale(web: Harness) -> None:
    """A dropped message may have been "this row is gone"; nothing corrects it later."""
    from oss_dashboard.bus import Message
    from oss_dashboard.service import TOPIC_ITEM
    from oss_dashboard.web.sse import event_stream
    from oss_dashboard.web.templating import build_templates
    from oss_dashboard.web.urlstate import parse_view
    from starlette.datastructures import QueryParams

    item = web.service.add_manual_item("stream me")
    bus = Bus(maxsize=2)
    subscription = bus.subscribe([TOPIC_ITEM])
    for _ in range(6):
        bus.publish(Message(topic=TOPIC_ITEM, payload=item))
    assert subscription.dropped == 4

    stream = event_stream(
        build_templates(), web.service, subscription, parse_view(QueryParams(""))
    )
    frames = [await anext(stream), await anext(stream)]
    subscription.close()
    frames.extend([frame async for frame in stream])

    # One warning, not one per dropped message, and the rows still flow.
    assert [frame["event"] for frame in frames] == ["stale", "item", "item"]
    assert subscription.dropped == 0


def _app_js() -> str:
    from oss_dashboard.web.routes import STATIC_DIR

    return (STATIC_DIR / "app.js").read_text(encoding="utf-8")


def _app_css() -> str:
    from oss_dashboard.web.routes import STATIC_DIR

    return (STATIC_DIR / "app.css").read_text(encoding="utf-8")


def _rule(css: str, selector: str) -> str:
    match = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css)
    assert match is not None, f"no rule for {selector}"
    return match.group(1)


def _filter_bar() -> str:
    from oss_dashboard.web.templating import TEMPLATES_DIR

    return (TEMPLATES_DIR / "partials" / "filters.html").read_text(encoding="utf-8")


def test_a_deferred_menu_names_the_axis_it_writes() -> None:
    """Every axis that holds several values at once is one of these menus, and
    every menu is one of those axes: the script writes a menu by its parameter
    name, so the two lists cannot drift."""
    from oss_dashboard.web.urlstate import MULTI_AXES

    bar = _filter_bar()
    assert set(re.findall(r'class="dd multi" data-axis="([^"]+)"', bar)) == MULTI_AXES
    # Every menu is reachable by id, so a swap that lands under an open one can
    # put it back open.
    assert bar.count("<details id=") == bar.count("<details ")


def test_a_tick_accumulates_and_the_close_applies() -> None:
    """GitHub's model: ticks pile up in the open menu and the axis is written
    once, when the menu closes. Escape is the way out that writes nothing."""
    js = _app_js()
    # A tick is not the navigation its href describes.
    pick = js[js.index("    const entry = event.target.closest('.menu [data-value]") :]
    pick = pick[: pick.index("\n  }, true);")]
    assert "event.preventDefault();" in pick
    assert "event.stopPropagation();" in pick
    assert "pick(dd, entry);" in pick

    toggle = js[js.index("if (dd.matches('.multi')) remember(dd);") :]
    toggle = toggle[: toggle.index("\n  }, true);")]
    assert "if (dd.matches('.multi') && dd.dataset.dirty) commit(dd);" in toggle

    assert "document.querySelectorAll('details.dd.multi[open]').forEach(forget);" in js


def test_the_axis_is_rewritten_from_what_stands_ticked() -> None:
    """The menu owns one parameter and nothing else in the URL, so a move that
    landed while it was open survives — the query is read at the close, not at
    the draw."""
    js = _app_js()
    build = js[js.index("function menuQuery(dd)") :]
    build = build[: build.index("\n  }\n")]
    assert "const params = searchNow();" in build
    assert "params.delete(axis);" in build
    assert "lit.forEach((el) => params.append(axis, el.dataset.value));" in build
    # A full set has its own spelling on the axes that name one.
    assert "if (dd.dataset.every && lit.length === menuValues(dd).length)" in build


def test_the_waking_bound_is_applied_with_the_ticks_beside_it() -> None:
    """It is a value on the Snooze axis, so it goes in when the menu closes and
    has no apply of its own. Without a script, Enter still submits the form."""
    bar = _filter_bar()
    snooze = bar[bar.index('id="f-snooze"') : bar.index('id="f-reminder"')]
    assert 'data-param="waking_before"' in snooze
    assert "type=\"submit\"" not in snooze
    assert "<form" in snooze and "hidden_inputs" in snooze

    js = _app_js()
    assert "if (dd && event.target.dataset.param) dd.dataset.dirty = '1';" in js
    fields = js[js.index("for (const field of menuFields(dd))") :]
    fields = fields[: fields.index("\n    }")]
    assert "params.delete(field.dataset.param);" in fields
    assert "if (field.value) params.append(field.dataset.param, field.value);" in fields


def test_all_and_any_act_on_the_pending_set() -> None:
    """They are one press for a set the ticks could build, not a door out of the
    menu, so nothing in a deferred menu applies before it closes."""
    js = _app_js()
    body = js[js.index("function pick(dd, entry)") :]
    body = body[: body.index("\n  }\n")]
    assert "menuValues(dd).forEach((el) => el.classList.add('on'));" in body
    assert "menuValues(dd).forEach((el) => el.classList.remove('on'));" in body
    assert "menuFields(dd).forEach((el) => { el.value = ''; });" in body
    # And they read back the set they stand for.
    assert (
        "if (all) all.classList.toggle('on', lit > 0 && "
        "lit === menuValues(dd).length);" in js
    )
    assert "if (none) none.classList.toggle('on', lit === 0);" in js


@pytest.mark.anyio
async def test_the_whole_view_is_one_fragment(web: Harness) -> None:
    """The filter bar reads this URL as much as the list does, so a filter change
    swaps both at once and no control is left answering for an older view."""
    web.service.add_manual_item("a plain todo")
    async with client(web) as http:
        page = (await http.get("/")).text
        assert 'id="dash-page"' in page

        fragment = (await http.get("/view")).text
        assert 'class="filters"' in fragment
        assert 'id="list-wrap"' in fragment
        assert "a plain todo" in fragment
        assert "<html" not in fragment

        # Built from the query, like every other rendering of it.
        filtered = (await http.get("/view?type=pr")).text
        assert "a plain todo" not in filtered
        assert 'data-value="pr"' in filtered


def test_a_filter_move_asks_the_stream_again() -> None:
    """A connection carries the filters it opened with, and the server answers
    "does this row still belong here" under them, so a view that moves in place
    needs a new connection."""
    js = _app_js()
    move = js[js.index("function goDash(params)") :]
    move = move[: move.index("\n  }\n")]
    assert "history.pushState(null, '', queryHref(params));" in move
    assert "dashRelist();" in move
    assert "openStream();" in move
    assert "if (source) source.close();" in js


def test_opening_a_dropdown_closes_every_other_one() -> None:
    js = _app_js()
    assert "addEventListener('toggle'" in js
    assert "closeMenus(dd)" in js
    assert "closeModal();\n    // Escape is the one way out" in js
    assert "if (!event.target.closest('details.dd')) closeMenus();" in js


def test_an_open_menu_is_pinned_to_the_viewport() -> None:
    """The list rounds its own corners and the modal scrolls its body, so an
    absolutely positioned menu is clipped by one or the other."""
    js = _app_js()
    assert "menu.style.position = 'fixed';" in js
    css = _app_css()
    assert "overflow" not in _rule(css, ".list")
    # A transformed ancestor would become the containing block for a fixed menu
    # and clip it against `overflow` all over again.
    assert "transform" not in _rule(css, ".modal")


def test_a_pinned_menu_is_clamped_to_the_space_it_has() -> None:
    """On a short viewport a long preset list fits neither above nor below; the
    menu scrolls rather than running its last entry off screen."""
    js = _app_js()
    assert "up = roomAbove > roomBelow;" in js
    assert "menu.style.maxHeight = room + 'px';" in js
    assert "menu.style.overflowY = 'auto';" in js
    # Measured unclamped, or a repin would keep the previous pass's ceiling.
    assert "menu.style.maxHeight = '';" in js


def test_a_menu_outranks_the_modal_it_may_be_opened_inside() -> None:
    css = _app_css()
    menu_z = int(re.search(r"z-index:(\d+)", _rule(css, ".dd > .menu")).group(1))
    modal_z = int(re.search(r"z-index:(\d+)", _rule(css, ".modal")).group(1))
    scrim_z = int(re.search(r"z-index:(\d+)", _rule(css, ".scrim")).group(1))
    assert menu_z > modal_z > scrim_z


def test_the_topbar_spans_the_window_but_its_contents_share_the_column() -> None:
    css = _app_css()
    assert "max-width" not in _rule(css, ".topbar")
    assert "max-width:1012px" in _rule(css, ".topbar-inner")
    assert "max-width:1012px" in _rule(css, ".wrap")


@pytest.mark.anyio
async def test_the_topbar_wraps_its_contents(web: Harness) -> None:
    async with client(web) as http:
        for path in ("/", "/insights", "/settings"):
            assert '<div class="topbar-inner">' in (await http.get(path)).text


def test_the_page_reloads_itself_when_the_stream_says_it_is_stale() -> None:
    js = _app_js()
    assert "addEventListener('stale'" in js
    assert "window.location.reload()" in js


def test_the_refresh_button_locks_itself_while_a_refresh_runs() -> None:
    """A second click only earns a 409; the button says so by being disabled."""
    js = _app_js()
    assert "refreshBtn.disabled = busy;" in js
    assert "if (refreshBtn.disabled) return;" in js
    assert "setRefreshBusy(true);" in js
    # Any frame but the last one means a run is in flight, so a tab that joined
    # one already running locks its button too, and the last frame frees it.
    # Only a dashboard frame speaks for this button: an insights press shares
    # the stream and must not unlock it.
    assert "if (insights) setInsightsBusy(!isEnd);" in js
    assert "else setRefreshBusy(!isEnd);" in js
    assert "function liveJoin()" in js


def test_a_reopened_stream_rereads_what_it_missed() -> None:
    """A reconnect cannot be replayed — the bus keeps no history and the frames
    carry no ids — so the page re-reads the fragments it was rendered with."""
    js = _app_js()
    assert "stream.addEventListener('open'" in js
    assert "if (!opened) { opened = true; return; }" in js
    assert "fetch('/list'" in js
    assert "relist();" in js
    assert "liveEnd();" in js
    assert "setInterval" not in js
    # A run may have ended while the stream was down; the next frame re-locks.
    assert "setRefreshBusy(false);" in js


@pytest.mark.anyio
async def test_a_row_that_stops_matching_is_sent_as_a_removal(web: Harness) -> None:
    """The stream says "no longer on this page", never "deleted"."""
    from oss_dashboard.web.sse import item_message
    from oss_dashboard.web.templating import build_templates
    from oss_dashboard.web.urlstate import parse_view
    from starlette.datastructures import QueryParams

    item = web.service.add_manual_item("about to be done")
    templates = build_templates()
    view = parse_view(QueryParams(""))
    now = web.service.now()

    live = item_message(templates, web.service, item, view, now)
    assert live["match"] is True
    assert "about to be done" in live["html"]
    assert live["group"]["key"] == "triage"

    done: Projection = web.service.mark_done(item.item_id)
    gone = item_message(templates, web.service, done, view, now)
    assert gone["match"] is False
    assert "html" not in gone
    assert web.service.store.get_item(item.item_id) is not None


# --- the log page -------------------------------------------------------------


@pytest.mark.anyio
async def test_every_page_carries_the_same_three_nav_links(web: Harness) -> None:
    async with client(web) as http:
        for path, current in (
            ("/", "/"),
            ("/log", "/log"),
            ("/settings", "/settings"),
        ):
            page = (await http.get(path)).text
            for link in ('href="/"', 'href="/log"', 'href="/settings"'):
                assert link in page
            assert f'<a href="{current}" aria-current="page">' in page


@pytest.mark.anyio
async def test_the_log_page_renders_with_nothing_recorded(web: Harness) -> None:
    async with client(web) as http:
        response = await http.get("/log")
    assert response.status_code == 200
    assert "Nothing here yet" in response.text


@pytest.mark.anyio
async def test_the_log_page_shows_a_run_and_the_actions_around_it(
    web: Harness,
) -> None:
    from oss_dashboard.routing import route as route_input
    from oss_dashboard.runs import RunKind, RunOutcome, begin_run, finish_run

    added = route_input("wg#7412", web.config)
    web.service.add_github_item(added)
    start = begin_run(web.service.store, RunKind.REFRESH)
    finish_run(
        web.service.store,
        start,
        viewer="me",
        outcome=RunOutcome(items_seen=44, items_recorded=44, rate_limit={"remaining": 4812}),
    )

    async with client(web) as http:
        page = (await http.get("/log")).text

    assert 'class="entry run"' in page
    assert "nothing changed" in page
    assert "44 items unchanged · rate limit 4,812 remaining" in page
    assert ">You<" in page
    assert "added 1" in page
    # The item line carries the same copy button as the main list.
    assert 'data-copy="https://github.com/gfx-rs/wgpu/issues/7412"' in page


@pytest.mark.anyio
async def test_a_failed_run_says_so_without_expanding(web: Harness) -> None:
    from oss_dashboard.runs import RunKind, RunOutcome, begin_run, finish_run

    start = begin_run(web.service.store, RunKind.REFRESH)
    finish_run(web.service.store, start, outcome=RunOutcome(error="bad credentials"))

    async with client(web) as http:
        page = (await http.get("/log")).text

    assert 'class="entry run failed"' in page
    assert "failed — bad credentials" in page


@pytest.mark.anyio
async def test_a_failed_run_that_wrote_events_still_renders_its_diff(
    web: Harness,
) -> None:
    """The refresh fell over half way; what it had already read is real."""
    from oss_dashboard.events import EventKind, ItemIdentity, ItemType
    from oss_dashboard.runs import RunKind, begin_run, finish_run

    from conftest import ev

    item = ItemIdentity.for_github("gfx-rs", "wgpu", 7412, ItemType.PR)
    web.service.store.ensure_item(item)
    start = begin_run(web.service.store, RunKind.REFRESH)
    web.service.record_observed(
        item,
        [
            ev(item, EventKind.ITEM_CREATED, utcnow(), actor="alice", title="Half read"),
            ev(item, EventKind.REVIEW_REQUESTED, utcnow(), actor="alice"),
        ],
        collector=start.collector,
    )
    finish_run(
        web.service.store, start, outcome=RunOutcome(error="the network went away")
    )

    async with client(web) as http:
        page = (await http.get("/log")).text

    assert 'class="entry run failed"' in page
    assert "the network went away" in page
    assert "Half read" in page
    assert "Became active" in page
    assert "Nothing was read and nothing changed." not in page


@pytest.mark.anyio
async def test_a_log_entry_links_the_item_into_the_list(web: Harness) -> None:
    """The reference goes to the row; only the mark beside it leaves for GitHub."""
    from oss_dashboard.events import EventKind, ItemIdentity, ItemType
    from oss_dashboard.runs import RunKind, RunOutcome, begin_run, finish_run

    from conftest import ev

    item = ItemIdentity.for_github("gfx-rs", "wgpu", 7412, ItemType.PR)
    web.service.store.ensure_item(item)
    start = begin_run(web.service.store, RunKind.REFRESH)
    web.service.record_observed(
        item,
        [
            ev(item, EventKind.ITEM_CREATED, utcnow(), actor="alice", title="Queries"),
            ev(item, EventKind.REVIEW_REQUESTED, utcnow(), actor="alice"),
        ],
        collector=start.collector,
    )
    finish_run(web.service.store, start, outcome=RunOutcome(items_seen=1))

    async with client(web) as http:
        page = (await http.get("/log")).text

    assert 'href="/#item-gh%3Agfx-rs%2Fwgpu%237412"' in page
    assert 'href="https://github.com/gfx-rs/wgpu/issues/7412"' in page
    assert 'aria-label="Open on GitHub"' in page
    # The reference itself must not be the way out to github.com any more.
    assert '<a class="ref" href="https://github.com' not in page


@pytest.mark.anyio
async def test_a_log_entry_links_where_the_item_is_now(web: Harness) -> None:
    """The run left it active; I have filed it since. The link follows it."""
    from oss_dashboard.events import EventKind, ItemIdentity, ItemType
    from oss_dashboard.runs import RunKind, RunOutcome, begin_run, finish_run

    from conftest import ev

    item = ItemIdentity.for_github("gfx-rs", "wgpu", 7412, ItemType.PR)
    web.service.store.ensure_item(item)
    start = begin_run(web.service.store, RunKind.REFRESH)
    web.service.record_observed(
        item,
        [
            ev(item, EventKind.ITEM_CREATED, utcnow(), actor="alice", title="Queries"),
            ev(item, EventKind.REVIEW_REQUESTED, utcnow(), actor="alice"),
        ],
        collector=start.collector,
    )
    finish_run(web.service.store, start, outcome=RunOutcome(items_seen=1))
    web.service.mark_done(item.item_id)

    async with client(web) as http:
        page = (await http.get("/log")).text
        listing = (await http.get("/?state=done")).text

    assert 'href="/?state=done#item-gh%3Agfx-rs%2Fwgpu%237412"' in page
    assert 'href="/#item-gh%3Agfx-rs%2Fwgpu%237412"' not in page
    assert 'id="item-gh:gfx-rs/wgpu#7412"' in listing


@pytest.mark.anyio
async def test_a_failed_run_that_wrote_nothing_says_exactly_that(
    web: Harness,
) -> None:
    from oss_dashboard.runs import RunKind, begin_run, finish_run

    start = begin_run(web.service.store, RunKind.REFRESH)
    finish_run(web.service.store, start, outcome=RunOutcome(error="bad credentials"))

    async with client(web) as http:
        page = (await http.get("/log")).text

    assert "Nothing was read and nothing changed." in page


@pytest.mark.anyio
async def test_a_run_entry_says_what_each_source_did(web: Harness) -> None:
    """The document asks for it, and a source that failed must be visible."""
    from oss_dashboard.runs import RunKind, SourceReport, begin_run, finish_run

    start = begin_run(web.service.store, RunKind.REFRESH)
    finish_run(
        web.service.store,
        start,
        outcome=RunOutcome(
            sources=(
                SourceReport(name="notifications", count=3, detail="3 threads"),
                SourceReport(
                    name="exclusive_pulls",
                    ok=False,
                    error="HTTP 502",
                ),
                SourceReport(
                    name="assigned", count=9, detail="9 items", incomplete=True
                ),
            ),
            items_seen=12,
            items_recorded=12,
        ),
    )

    async with client(web) as http:
        page = (await http.get("/log")).text

    assert "notifications — 3 threads" in page
    assert "exclusive_pulls — failed: HTTP 502" in page
    assert 'class="src bad"' in page
    assert "assigned — 9 items (incomplete" in page
    assert 'class="src warn"' in page


@pytest.mark.anyio
async def test_the_feed_fragment_matches_the_page(web: Harness) -> None:
    """The page swaps this in when a run ends, so the two must agree."""
    async with client(web) as http:
        page = (await http.get("/log")).text
        fragment = (await http.get("/log/feed")).text
    assert fragment.strip() in page
    assert "<html" not in fragment


@pytest.mark.anyio
async def test_the_log_page_pages_with_an_older_link(web: Harness) -> None:
    from oss_dashboard.runs import RunKind, RunOutcome, begin_run, finish_run

    from oss_dashboard.web.routes import LOG_PAGE_SIZE

    for _ in range(LOG_PAGE_SIZE + 1):
        start = begin_run(web.service.store, RunKind.REFRESH)
        finish_run(web.service.store, start, outcome=RunOutcome())

    async with client(web) as http:
        first = (await http.get("/log")).text
        second = (await http.get(f"/log?offset={LOG_PAGE_SIZE}")).text

    assert f'href="/log?offset={LOG_PAGE_SIZE}"' in first
    assert first.count('class="entry run"') == LOG_PAGE_SIZE
    assert second.count('class="entry run"') == 1
    assert 'href="/log?offset=' not in second


@pytest.mark.anyio
async def test_a_refresh_is_recorded_as_a_run(tmp_path: Path) -> None:
    config = Config.defaults(tmp_path / "config.toml")
    service = Service(Store(tmp_path / "data.db"), config, Bus())

    async def refresh_fn(collector=None) -> None:
        return None

    app = create_app(service, refresh_fn=refresh_fn)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://dash"
    ) as http:
        await http.post("/refresh")
        await app.state.refresh_task

    runs = service.store.runs()
    assert len(runs) == 1
    assert runs[0].kind.value == "refresh"
    assert runs[0].ok


@pytest.mark.anyio
async def test_a_refresh_that_raised_is_recorded_with_its_error(tmp_path: Path) -> None:
    config = Config.defaults(tmp_path / "config.toml")
    service = Service(Store(tmp_path / "data.db"), config, Bus())

    async def refresh_fn(collector=None) -> None:
        raise RuntimeError("the network went away")

    app = create_app(service, refresh_fn=refresh_fn)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://dash"
    ) as http:
        await http.post("/refresh")
        await app.state.refresh_task

    runs = service.store.runs()
    assert len(runs) == 1
    assert not runs[0].ok
    assert "the network went away" in runs[0].outcome.error


@pytest.mark.anyio
async def test_the_fetch_behind_the_add_field_is_recorded_as_a_run(
    tmp_path: Path,
) -> None:
    web, _ = with_fetch(tmp_path, FetchOutcome(ok=True))
    async with client(web) as http:
        await http.post("/add", data={"text": "wg#7412"}, headers=form_headers())

    runs = web.service.store.runs()
    assert len(runs) == 1
    assert runs[0].kind.value == "item_fetch"
    # The add is my action, so it is outside the span the fetch wrote.
    assert runs[0].seq_from == 1
    assert runs[0].seq_to == 1


@pytest.mark.anyio
async def test_a_fetch_that_raised_is_recorded_with_its_error(tmp_path: Path) -> None:
    web, _ = with_fetch(tmp_path, RuntimeError("no token"))
    async with client(web) as http:
        await http.post("/add", data={"text": "wg#7412"}, headers=form_headers())

    runs = web.service.store.runs()
    assert len(runs) == 1
    assert "no token" in runs[0].outcome.error


@pytest.mark.anyio
async def test_the_cluster_window_is_editable_from_the_settings_page(
    web: Harness,
) -> None:
    async with client(web) as http:
        assert 'name="cluster_window_minutes"' in (await http.get("/settings")).text
        response = await http.post(
            "/settings/log", data={"cluster_window_minutes": "25"}
        )
        assert response.status_code == 303
        assert 'value="25"' in (await http.get("/settings")).text

    written = web.path.read_text(encoding="utf-8")
    assert "cluster_window_minutes = 25" in written
    assert "# Kept by hand. This comment must survive every settings write." in written


@pytest.mark.anyio
async def test_a_bad_cluster_window_is_refused(web: Harness) -> None:
    async with client(web) as http:
        response = await http.post(
            "/settings/log", data={"cluster_window_minutes": "-4"}
        )
    assert response.status_code == 303
    assert "error=" in response.headers["location"]


@pytest.mark.anyio
async def test_the_rate_limit_floor_is_editable_from_the_settings_page(
    web: Harness,
) -> None:
    async with client(web) as http:
        page = (await http.get("/settings")).text
        assert 'name="rate_limit_floor" value="1000"' in page
        response = await http.post(
            "/settings/insights", data={"rate_limit_floor": "250"}
        )
        assert response.status_code == 303
        assert (
            'name="rate_limit_floor" value="250"' in (await http.get("/settings")).text
        )

    written = web.path.read_text(encoding="utf-8")
    assert "rate_limit_floor = 250" in written
    assert "# Kept by hand. This comment must survive every settings write." in written


@pytest.mark.anyio
async def test_a_bad_rate_limit_floor_is_refused(web: Harness) -> None:
    async with client(web) as http:
        response = await http.post(
            "/settings/insights", data={"rate_limit_floor": "-4"}
        )
        assert response.status_code == 303
        assert "error=" in response.headers["location"]
        assert 'name="rate_limit_floor" value="1000"' in (
            await http.get("/settings")
        ).text

    assert "rate_limit_floor" not in web.path.read_text(encoding="utf-8")


def _seed_authors(web: Harness, *authors: str) -> None:
    """One stored pull request per author, each in wgpu."""
    from oss_dashboard.insights.models import PrSnapshot, PrState
    from oss_dashboard.insights.store import InsightsStore

    now = datetime.now(timezone.utc)
    store = InsightsStore(web.service.store)
    for number, author in enumerate(authors, start=1):
        store.upsert_pr(
            "gfx-rs/wgpu",
            PrSnapshot(
                number=number,
                node_id=f"PR_{number}",
                title=f"pull request {number}",
                author=author,
                author_association="NONE",
                state=PrState.CLOSED,
                is_draft=True,
                created_at=now - timedelta(days=1),
                updated_at=now - timedelta(days=1),
                closed_at=now - timedelta(days=1),
                merged_at=None,
                assignees=(),
            ),
        )


def _excluded_rows(page: str) -> list[tuple[str, str]]:
    """Each excluded login and the count drawn next to it."""
    return re.findall(r"<td><code>([^<]+)</code></td>\s*<td>(\d+)</td>", page)


@pytest.mark.anyio
async def test_the_excluded_authors_show_how_many_stored_prs_each_matches(
    web: Harness,
) -> None:
    _seed_authors(web, "mergify", "Mergify", "quartzvale")
    async with client(web) as http:
        page = (await http.get("/settings")).text
    assert _excluded_rows(page) == [("mergify", "2")]


@pytest.mark.anyio
async def test_an_excluded_author_is_added_and_removed_from_the_settings_page(
    web: Harness,
) -> None:
    _seed_authors(web, "mergify", "quartzvale")
    async with client(web) as http:
        added = await http.post(
            "/settings/insights/excluded/add", data={"login": "@QuartzVale"}
        )
        assert added.status_code == 303
        assert "error=" not in added.headers["location"]
        assert _excluded_rows((await http.get("/settings")).text) == [
            ("mergify", "1"),
            ("QuartzVale", "1"),
        ]

        removed = await http.post(
            "/settings/insights/excluded/remove", data={"login": "mergify"}
        )
        assert removed.status_code == 303
        assert _excluded_rows((await http.get("/settings")).text) == [
            ("QuartzVale", "1"),
        ]

    written = web.path.read_text(encoding="utf-8")
    assert 'excluded_authors = ["QuartzVale"]' in written
    assert "# Kept by hand. This comment must survive every settings write." in written


@pytest.mark.anyio
async def test_a_login_already_excluded_is_refused(web: Harness) -> None:
    async with client(web) as http:
        response = await http.post(
            "/settings/insights/excluded/add", data={"login": "MERGIFY"}
        )
    assert response.status_code == 303
    assert "error=" in response.headers["location"]
    assert "excluded_authors" not in web.path.read_text(encoding="utf-8")


def test_the_log_page_replaces_its_feed_when_a_run_ends() -> None:
    """No polling and no second SSE topic: one fetch of the fragment."""
    js = _app_js()
    assert "fetch('/log/feed'" in js
    assert "liveEnd();" in js
    assert "setInterval" not in js


# --- data management ----------------------------------------------------------
# The two erasures. Each is whole, each is behind a phrase I have to type, and
# neither may reach the other's tables or the settings file.


def _seed_insights(web: Harness) -> object:
    """One pull request with a timeline, a fetch record and a permission row."""
    from oss_dashboard.insights.models import (
        EventKind as TimelineKind,
    )
    from oss_dashboard.insights.models import (
        PrSnapshot,
        PrState,
        RepoFetchState,
        TimelineEvent,
    )
    from oss_dashboard.insights.store import InsightsStore

    now = utcnow()
    store = InsightsStore(web.service.store)
    store.upsert_pr(
        "gfx-rs/wgpu",
        PrSnapshot(
            number=11,
            node_id="PR_11",
            title="mipmap generation",
            author="quartzvale",
            author_association="CONTRIBUTOR",
            state=PrState.OPEN,
            is_draft=False,
            created_at=now - timedelta(days=9),
            updated_at=now - timedelta(days=1),
            closed_at=None,
            merged_at=None,
            assignees=("cwfitzgerald",),
        ),
    )
    store.replace_events(
        "gfx-rs/wgpu",
        11,
        [
            TimelineEvent(
                key="c11",
                number=11,
                kind=TimelineKind.COMMENT,
                actor="cwfitzgerald",
                actor_association="MEMBER",
                review_state=None,
                subject=None,
                occurred_at=now - timedelta(days=4),
            )
        ],
    )
    store.set_repo_state(
        "gfx-rs/wgpu",
        RepoFetchState(last_refreshed_at=now, watermark=now, backfill_done=True),
    )
    store.set_permissions("gfx-rs/wgpu", {"cwfitzgerald": "admin"}, now)
    return store


@pytest.mark.anyio
async def test_the_settings_page_says_what_each_erasure_takes_and_what_to_type(
    web: Harness,
) -> None:
    web.service.add_manual_item("something to lose")
    _seed_insights(web)
    async with client(web) as http:
        page = (await http.get("/settings")).text

    assert "Data management" in page
    assert 'action="/settings/erase/insights"' in page
    assert 'action="/settings/erase/dashboard"' in page
    # The phrase is printed, so there is nothing to guess, and the field carries
    # it as a pattern as well — the server is still the gate.
    assert "<code>insights data</code>" in page
    assert "<code>dashboard data</code>" in page
    assert 'pattern="insights data"' in page
    assert 'pattern="dashboard data"' in page
    assert '<button class="btn danger" type="submit">Erase insights data' in page
    assert '<button class="btn danger" type="submit">Erase dashboard data' in page
    # Counted, so pressing is an informed act and the aftermath is visible.
    assert "1 pull request for 1 repository" in page
    assert "1 event over 1 item" in page


@pytest.mark.anyio
@pytest.mark.parametrize(
    "path", ["/settings/erase/insights", "/settings/erase/dashboard"]
)
@pytest.mark.parametrize(
    "typed", [None, "", "  ", "insights", "dashboard", "erase", "INSIGHTS DATA"]
)
async def test_an_erase_without_the_phrase_deletes_nothing(
    web: Harness, path: str, typed: str | None
) -> None:
    web.service.add_manual_item("keep me")
    _seed_insights(web)
    store = web.service.store
    before = (store.event_count(), store.item_count())

    async with client(web) as http:
        response = await http.post(
            path, data={} if typed is None else {"confirm": typed}
        )

    assert response.status_code == 303
    assert "error=" in response.headers["location"]
    assert (store.event_count(), store.item_count()) == before
    assert store.connection.execute(
        "SELECT COUNT(*) AS n FROM insights_prs"
    ).fetchone()["n"] == 1


@pytest.mark.anyio
async def test_erasing_the_insights_data_leaves_the_log_and_the_settings(
    web: Harness,
) -> None:
    item = web.service.add_manual_item("keep me")
    _seed_insights(web)
    store = web.service.store
    settings_before = web.path.read_text(encoding="utf-8")

    async with client(web) as http:
        response = await http.post(
            "/settings/erase/insights", data={"confirm": "insights data"}
        )
        assert response.status_code == 303
        assert "notice=" in response.headers["location"]
        page = (await http.get("/insights")).text

    for table in ("insights_prs", "insights_timeline", "insights_repo_state",
                  "insights_permissions"):
        assert store.connection.execute(
            f"SELECT COUNT(*) AS n FROM {table}"
        ).fetchone()["n"] == 0
    # Out of scope: my log, my item, and the file this page writes.
    assert store.event_count() == 1
    assert web.service.projection(item.item_id) is not None
    assert web.path.read_text(encoding="utf-8") == settings_before
    # The page reads as a repository with nothing stored.
    assert "mipmap generation" not in page
    assert "0 PRs tracked \u00b7 refreshed never" in page


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("path", "task_name", "phrase"),
    [
        ("/settings/erase/insights", "insights_task", "insights data"),
        ("/settings/erase/dashboard", "refresh_task", "dashboard data"),
    ],
)
async def test_an_erase_waits_for_its_refresh(
    web: Harness, path: str, task_name: str, phrase: str
) -> None:
    web.service.add_manual_item("keep me")
    _seed_insights(web)
    store = web.service.store
    before = (store.event_count(), store.item_count())
    task = asyncio.create_task(asyncio.Event().wait())
    setattr(web.app.state, task_name, task)
    try:
        async with client(web) as http:
            response = await http.post(path, data={"confirm": phrase})
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert response.status_code == 303
    assert "error=" in response.headers["location"]
    assert (store.event_count(), store.item_count()) == before
    assert store.connection.execute(
        "SELECT COUNT(*) AS n FROM insights_prs"
    ).fetchone()["n"] == 1


@pytest.mark.anyio
async def test_erasing_the_dashboard_data_leaves_the_insights_store_and_the_settings(
    web: Harness,
) -> None:
    item = web.service.add_manual_item("lose me")
    web.service.mark_done(item.item_id)
    _seed_insights(web)
    from oss_dashboard.runs import RunKind, RunRecord

    store = web.service.store
    store.set_fetch_state("notifications:since", utcnow().isoformat())
    store.record_run(
        RunRecord(
            run_id="run-1",
            kind=RunKind.REFRESH,
            started_at=utcnow(),
            finished_at=utcnow(),
            seq_from=0,
            seq_to=store.max_event_seq(),
            event_seqs=(),
        )
    )

    async with client(web) as http:
        response = await http.post(
            "/settings/erase/dashboard", data={"confirm": "dashboard data"}
        )
        assert response.status_code == 303
        assert "notice=" in response.headers["location"]
        index = (await http.get("/?state=all")).text
        log = (await http.get("/log")).text
        insights = (await http.get("/insights")).text

    assert store.event_count() == 0
    assert store.item_count() == 0
    assert store.run_count() == 0
    # A first refresh from here: no watermark and no cursor is left.
    assert store.get_fetch_state("notifications:since") is None
    assert "lose me" not in rendered_list(index)
    assert "run-1" not in log
    # Out of scope: the insights store and the settings file.
    assert "mipmap generation" in insights
    assert (
        "# Kept by hand. This comment must survive every settings write."
        in web.path.read_text(encoding="utf-8")
    )
    assert [repo.full_name for repo in Config.load(web.path).repositories] == [
        "gfx-rs/wgpu",
        "connorf/solo",
    ]


@pytest.mark.anyio
async def test_an_erase_tells_every_connected_page_to_start_over(
    web: Harness,
) -> None:
    """No per-row message can carry a page to a store with nothing in it, so the
    erasures send the one event that already means "start over"."""
    from oss_dashboard.service import TOPIC_ITEM, TOPIC_STALE
    from oss_dashboard.web.sse import event_stream
    from oss_dashboard.web.templating import build_templates
    from oss_dashboard.web.urlstate import parse_view
    from starlette.datastructures import QueryParams

    subscription = web.service.bus.subscribe([TOPIC_ITEM, TOPIC_STALE])
    async with client(web) as http:
        await http.post(
            "/settings/erase/dashboard", data={"confirm": "dashboard data"}
        )
        await http.post(
            "/settings/erase/insights", data={"confirm": "insights data"}
        )
        # A refused erase changes nothing, so it says nothing.
        await http.post("/settings/erase/insights", data={"confirm": "nope"})

    stream = event_stream(
        build_templates(), web.service, subscription, parse_view(QueryParams(""))
    )
    subscription.close()
    frames = [frame async for frame in stream]
    assert [frame["event"] for frame in frames] == ["stale", "stale"]


@pytest.mark.anyio
async def test_an_insights_erase_retires_the_derivations_held_in_this_process(
    web: Harness,
) -> None:
    """A trace cached under the version the rows were read at must not outlive
    them: the page would draw pull requests the store no longer holds."""
    _seed_insights(web)
    async with client(web) as http:
        assert "mipmap generation" in (await http.get("/insights")).text
        assert web.app.state.insights_derivations._entries
        await http.post(
            "/settings/erase/insights", data={"confirm": "insights data"}
        )
        assert not web.app.state.insights_derivations._entries
        page = (await http.get("/insights")).text

    assert "mipmap generation" not in page


# --- what the file holds ------------------------------------------------------


def storage_section(page: str) -> str:
    """Just the storage section, so the erase notes above it cannot answer."""
    return page[page.index("What the file holds") :]


@pytest.mark.anyio
async def test_the_settings_page_says_what_the_file_holds(web: Harness) -> None:
    """Below the erase buttons: the size on disk, both shares, and the
    repositories the rows are for."""
    from oss_dashboard.storage import format_size, storage_report

    _seed_insights(web)
    store = web.service.store
    identity = ItemIdentity.for_github("gfx-rs", "wgpu", 11, ItemType.PR)
    store.append(
        Event(
            item_id=store.ensure_item(identity).item_id,
            kind=EventKind.COMMENT,
            occurred_at=utcnow(),
            natural_key="storage:1",
            actor="quartzvale",
            payload={"body": "x" * 300},
        )
    )

    async with client(web) as http:
        response = await http.get("/settings")
    assert response.status_code == 200
    section = storage_section(response.text)

    report = storage_report(store)
    assert report.dashboard > 0
    assert report.insights > 0
    assert format_size(report.total) in section
    assert f"{format_size(report.dashboard)} of dashboard data" in section
    assert f"{format_size(report.insights)} of insights data" in section
    assert "gfx-rs/wgpu" in section


@pytest.mark.anyio
async def test_the_storage_section_reads_as_zero_before_anything_is_stored(
    web: Harness,
) -> None:
    """The file has a size from the first migration, so the total stands while
    a share is nothing at all."""
    from oss_dashboard.storage import storage_report

    async with client(web) as http:
        section = storage_section((await http.get("/settings")).text)

    report = storage_report(web.service.store)
    assert report.total > 0
    assert report.insights == 0
    assert "0 B of insights data" in section


@pytest.mark.anyio
async def test_the_top_bar_says_when_a_search_cannot_see_a_new_item(
    web: Harness,
) -> None:
    """A search past GitHub's result cap walks backwards through what the cap
    hid, and its query excludes everything updated since. That is a state the
    whole app is in, so it is on every page until it drains — not only in the
    run line of the press that caused it."""
    from oss_dashboard.github.fetch_state import (
        FetchState,
        search_backfill_before_key,
    )

    async with client(web) as http:
        before = (await http.get("/")).text
    assert "reading older matches" not in before

    FetchState(web.service.store).set(
        search_backfill_before_key("review_requested"),
        datetime(2026, 8, 12, tzinfo=timezone.utc).isoformat(),
    )

    async with client(web) as http:
        pages = [(await http.get(path)).text for path in ("/", "/insights", "/log")]

    for page in pages:
        assert "review requested from me is reading older matches" in page
        assert "back to Aug 12, 2026" in page
        assert "new items may not appear until this finishes" in page


@pytest.mark.anyio
async def test_the_top_bar_line_goes_when_the_backfill_drains(web: Harness) -> None:
    """The source clears the key when a walk ends without reaching the cap, and
    the line has to go with it: a warning that outlives its cause is noise."""
    from oss_dashboard.github.fetch_state import (
        FetchState,
        search_backfill_before_key,
    )

    state = FetchState(web.service.store)
    key = search_backfill_before_key("assigned")
    state.set(key, datetime(2026, 8, 12, tzinfo=timezone.utc).isoformat())
    state.set(key, "")

    async with client(web) as http:
        assert "reading older matches" not in (await http.get("/")).text


# --- wait clock tiers ---------------------------------------------------------


@pytest.mark.anyio
async def test_the_waiting_menu_offers_the_configured_tiers(web: Harness) -> None:
    """The chips are the tiers, spelled the way this page's clock spells them."""
    async with client(web) as http:
        assert waiting_menu((await http.get("/")).text) == ["3d", "1w"]

        await http.post(
            "/settings/tiers/add",
            data={"page": "dashboard", "threshold": "36h", "color": "#9a6700"},
        )

        # Spelled the way this page's clock spells a length, so 36 hours reads
        # `1d` here and `36h` in the settings file that holds it.
        assert waiting_menu((await http.get("/")).text) == ["1d", "3d", "1w"]


@pytest.mark.anyio
async def test_a_length_i_type_is_not_one_of_the_chips(web: Harness) -> None:
    """The slot beside the chips takes any length, and the page comes back
    holding it, so the filter reads as set rather than as nothing."""
    async with client(web) as http:
        page = (await http.get("/?waiting=36h")).text

    assert '<input type="text" name="waiting" value="36h"' in page
    assert "36h" not in waiting_menu(page)
    # The field refuses a length it cannot read rather than submitting one the
    # page would then drop without saying anything.
    assert f'pattern="{LENGTH_PATTERN}"' in page


@pytest.mark.anyio
async def test_tiers_are_added_retimed_recoloured_and_removed(web: Harness) -> None:
    async with client(web) as http:
        await http.post(
            "/settings/tiers/add",
            data={"page": "insights", "threshold": "2w", "color": "#0969da"},
        )
        added = Config.load(web.path).insights_wait_tiers
        assert [tier.threshold for tier in added] == [
            timedelta(days=3),
            timedelta(weeks=2),
            timedelta(days=21),
        ]

        await http.post(
            "/settings/tiers",
            data={
                "page": "insights",
                "threshold_0": "5d",
                "color_0": "#111111",
                "threshold_1": "2w",
                "color_1": "#0969da",
                "threshold_2": "3w",
                "color_2": "#cf222e",
            },
        )
        saved = Config.load(web.path).insights_wait_tiers
        assert saved[0] == WaitTier(timedelta(days=5), "#111111")

        await http.post(
            "/settings/tiers/remove", data={"page": "insights", "index": "1"}
        )
        left = Config.load(web.path).insights_wait_tiers

    assert [tier.threshold for tier in left] == [timedelta(days=5), timedelta(days=21)]
    # The dashboard's list is its own and never moved.
    assert [tier.threshold for tier in Config.load(web.path).wait_tiers] == [
        timedelta(days=3),
        timedelta(days=7),
    ]


@pytest.mark.anyio
async def test_a_length_that_does_not_read_is_refused_and_changes_nothing(
    web: Harness,
) -> None:
    before = web.path.read_text(encoding="utf-8")

    async with client(web) as http:
        response = await http.post(
            "/settings/tiers/add",
            data={"page": "dashboard", "threshold": "soon", "color": "#9a6700"},
        )

    assert response.status_code == 303
    assert "error=" in response.headers["location"]
    assert web.path.read_text(encoding="utf-8") == before


@pytest.mark.anyio
async def test_the_settings_screen_draws_a_clock_in_each_tier_colour(
    web: Harness,
) -> None:
    """The preview is the row's own markup, so what it shows is what a row does."""
    async with client(web) as http:
        page = (await http.get("/settings")).text

    assert "Wait clock tiers" in page
    assert '<span class="wait" style="color:color-mix(in srgb,#9a6700 65%,var(--fg))"' in page
    assert 'name="threshold_0" value="3d"' in page


# --- settings sections --------------------------------------------------------
# A settings write answers a form post with the redirect a browser follows, and
# the same write answers a page that named its section with that section redrawn.
# The two must never say different things.

SECTION = {"x-settings-section": "theme"}


@pytest.mark.anyio
async def test_a_named_section_comes_back_redrawn(web: Harness) -> None:
    async with client(web) as http:
        response = await http.post(
            "/settings/theme", data={"theme": "dark"}, headers=SECTION
        )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["error"] is None
    assert body["section"] == "theme"
    assert body["theme"] == "dark"
    assert 'data-section="theme"' in body["html"]
    assert 'value="dark" checked' in body["html"]
    assert Config.load(web.path).theme.value == "dark"


@pytest.mark.anyio
async def test_an_unnamed_section_still_gets_the_redirect(web: Harness) -> None:
    """A browser without scripting posts the same form and must be redirected."""
    async with client(web) as http:
        response = await http.post("/settings/theme", data={"theme": "dark"})
    assert response.status_code == 303
    assert response.headers["location"] == "/settings"


@pytest.mark.anyio
async def test_a_refused_write_says_so_in_the_section_answer(web: Harness) -> None:
    async with client(web) as http:
        response = await http.post(
            "/settings/theme", data={"theme": "chartreuse"}, headers=SECTION
        )
    body = response.json()
    assert body["ok"] is False
    assert body["error"] == "unknown theme"
    assert 'value="system" checked' in body["html"]


@pytest.mark.anyio
async def test_a_section_redraw_reads_the_written_value(web: Harness) -> None:
    async with client(web) as http:
        await http.post(
            "/settings/log",
            data={"cluster_window_minutes": "45"},
            headers={"x-settings-section": "log"},
        )
        fragment = await http.get("/settings/section", params={"name": "log"})
    assert fragment.status_code == 200
    assert 'value="45"' in fragment.text
    assert 'data-section="log"' in fragment.text


@pytest.mark.anyio
async def test_an_unknown_section_is_not_a_section(web: Harness) -> None:
    async with client(web) as http:
        assert (
            await http.get("/settings/section", params={"name": "nope"})
        ).status_code == 404
        response = await http.post(
            "/settings/theme",
            data={"theme": "dark"},
            headers={"x-settings-section": "nope"},
        )
    assert response.status_code == 303


@pytest.mark.anyio
async def test_every_section_the_page_draws_can_be_drawn_alone(web: Harness) -> None:
    """The page is its sections. One that only the whole page can draw would be
    a section a write cannot redraw."""
    async with client(web) as http:
        page = (await http.get("/settings")).text
        for name in SETTINGS_SECTIONS:
            assert f'data-section="{name}"' in page
            fragment = await http.get("/settings/section", params={"name": name})
            assert fragment.status_code == 200
            assert f'data-section="{name}"' in fragment.text


@pytest.mark.anyio
async def test_a_preset_is_removed_by_the_press_and_not_by_an_edit(
    web: Harness,
) -> None:
    """The remove field rides on the button, so redrawing after a rename cannot
    drop a preset."""
    async with client(web) as http:
        before = web.service.snooze_presets
        assert len(before) > 1
        form = {"count": str(len(before) + 1), "default_wake_time": "09:00"}
        for index, preset in enumerate(before):
            form[f"p{index}_order"] = str(index + 1)
            form[f"p{index}_label"] = preset.label
            form[f"p{index}_kind"] = preset.kind.value
            form[f"p{index}_amount"] = "1"
            form[f"p{index}_unit"] = "days"
            form[f"p{index}_weekday"] = "monday"
            form[f"p{index}_time"] = ""
        form["p0_label"] = "renamed"

        await http.post("/settings/snooze", data=form)
        assert [p.label for p in web.service.snooze_presets][0] == "renamed"
        assert len(web.service.snooze_presets) == len(before)

        removed = await http.post(
            "/settings/snooze",
            data={**form, "p0_remove": "1"},
            headers={"x-settings-section": "presets"},
        )
        assert removed.json()["ok"] is True
        assert len(web.service.snooze_presets) == len(before) - 1
