from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from oss_dashboard.config import Config
from oss_dashboard.events import Event, EventKind, ItemIdentity, ItemType, RepoKind
from oss_dashboard.service import Service
from oss_dashboard.store import Store

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)


def at(**offset: float) -> datetime:
    """A timestamp relative to the fixed clock origin `T0`."""
    return T0 + timedelta(**offset)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with Store(tmp_path / "data.db") as opened:
        yield opened


@pytest.fixture
def config() -> Config:
    cfg = Config.defaults()
    cfg.add_repository("gfx-rs", "wgpu", RepoKind.SHARED, make_default=True)
    cfg.add_repository("gfx-rs", "naga", RepoKind.SHARED)
    cfg.add_repository("connorf", "solo", RepoKind.EXCLUSIVE)
    return cfg


@pytest.fixture
def service(store: Store, config: Config) -> Service:
    return Service(store, config, clock=lambda: at(days=30))


def pr(number: int = 1, owner: str = "gfx-rs", repo: str = "wgpu") -> ItemIdentity:
    return ItemIdentity.for_github(owner, repo, number, ItemType.PR)


def issue(number: int = 1, owner: str = "connorf", repo: str = "solo") -> ItemIdentity:
    return ItemIdentity.for_github(owner, repo, number, ItemType.ISSUE)


_counter = 0


def ev(
    identity: ItemIdentity,
    kind: EventKind,
    when: datetime,
    *,
    actor: str | None = None,
    by_me: bool = False,
    key: str | None = None,
    **payload: object,
) -> Event:
    """Build an event with a unique natural key unless one is given."""
    global _counter
    _counter += 1
    return Event(
        item_id=identity.item_id,
        kind=kind,
        occurred_at=when,
        natural_key=key or f"{kind.value}:test-{_counter}",
        actor=actor,
        by_me=by_me,
        payload=payload,
    )


def kind_change(
    identity: ItemIdentity, when: datetime, repo_kind: RepoKind | str
) -> Event:
    """A `tool.repo_kind_changed` event; its payload key collides with `ev`'s."""
    return Event(
        item_id=identity.item_id,
        kind=EventKind.REPO_KIND_CHANGED,
        occurred_at=when,
        natural_key=f"{EventKind.REPO_KIND_CHANGED.value}:{identity.item_id}:{when.isoformat()}",
        by_me=True,
        payload={"kind": RepoKind(repo_kind).value},
    )
