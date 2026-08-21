"""One repository's insights slice, as a file.

Export writes the repository's rows — PR snapshots, timelines, the fetch
state, and the permission cache — so one person's backfill can spare another
the walk. Import replaces that repository's stored rows wholesale, which is
safe because the store is a rebuildable cache and GitHub stays its source of
truth. Neither touches GitHub.

The file opens with a magic number and a version slug; import rejects a file
whose magic or version does not match exactly. The format promises nothing
across versions, so any change to what travels bumps the slug.
"""

from __future__ import annotations

import json
import re

import zstandard

from ..store import Store
from .store import InsightsStore

__all__ = ["MAGIC", "VERSION", "TransferError", "export_repo", "import_repo"]

MAGIC = b"OSSDINSX"
VERSION = b"insights-v1"
_HEADER = MAGIC + VERSION + b"\n"

#: Every table that holds a repository's slice, each keyed by a `repo` column.
_TABLES = (
    "insights_prs",
    "insights_timeline",
    "insights_repo_state",
    "insights_permissions",
)

_REPO_SHAPE = re.compile(r"^[^/\s]+/[^/\s]+$")


class TransferError(Exception):
    """A file this build must not import, and why."""


def export_repo(store: Store, repo: str) -> bytes:
    """The repository's slice of the insights store, as one file's bytes."""
    key = repo.strip().lower()
    if not _REPO_SHAPE.match(key):
        raise TransferError(f"not an owner/name repository: {repo!r}")
    tables: dict[str, dict[str, object]] = {}
    for table in _TABLES:
        cursor = store.connection.execute(
            f"SELECT * FROM {table} WHERE repo = ?", (key,)
        )
        columns = [description[0] for description in cursor.description]
        tables[table] = {
            "columns": columns,
            "rows": [list(row) for row in cursor.fetchall()],
        }
    payload = json.dumps(
        {"repo": key, "tables": tables}, separators=(",", ":")
    ).encode()
    return _HEADER + zstandard.ZstdCompressor().compress(payload)


def import_repo(store: Store, blob: bytes) -> str:
    """Replace one repository's slice with the file's, returning the repository.

    The file names the repository; any owner/name is accepted, configured or
    not. Whatever the store held for it goes, together or not at all.
    """
    if not blob.startswith(MAGIC):
        raise TransferError("not an insights export")
    newline = blob.find(b"\n", len(MAGIC))
    if newline < 0 or blob[len(MAGIC) : newline] != VERSION:
        raise TransferError("insights export from an incompatible version")
    try:
        payload = json.loads(zstandard.ZstdDecompressor().decompress(blob[newline + 1 :]))
    except (zstandard.ZstdError, ValueError) as error:
        raise TransferError("unreadable insights export") from error
    repo = payload.get("repo") if isinstance(payload, dict) else None
    if not isinstance(repo, str) or not _REPO_SHAPE.match(repo) or repo != repo.lower():
        raise TransferError("insights export names no repository")
    tables = payload.get("tables")
    if not isinstance(tables, dict):
        raise TransferError("unreadable insights export")

    with store.transaction() as conn:
        for table in _TABLES:
            data = tables.get(table)
            if not isinstance(data, dict):
                raise TransferError(f"insights export is missing {table}")
            columns, rows = data.get("columns"), data.get("rows")
            if not isinstance(columns, list) or not isinstance(rows, list):
                raise TransferError(f"insights export is missing {table}")
            actual = {
                row["name"]
                for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            # Column names reach SQL, so only names the table already has may.
            if "repo" not in columns or not set(columns) <= actual:
                raise TransferError(f"insights export does not fit {table}")
            at_repo = columns.index("repo")
            conn.execute(f"DELETE FROM {table} WHERE repo = ?", (repo,))
            names = ",".join(columns)
            marks = ",".join("?" * len(columns))
            conn.executemany(
                f"INSERT INTO {table} ({names}) VALUES ({marks})",
                (
                    [repo if i == at_repo else cell for i, cell in enumerate(row)]
                    for row in rows
                    if isinstance(row, list) and len(row) == len(columns)
                ),
            )
    InsightsStore(store).invalidate([repo])
    return repo
