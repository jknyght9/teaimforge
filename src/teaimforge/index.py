# SPDX-License-Identifier: Apache-2.0
"""The index: a SQLite cache of the log, for queries.

The event log is the record; the index is generated from it and is safe to
delete. It remembers the log's size and the hash of its last line; when either
differs, the index is rebuilt from a full replay before it answers. A rebuild
writes a new file and renames it into place, so a reader never sees half of
one.

``reindex`` also repairs the item files: a front-matter ``state`` that
disagrees with the log is rewritten (the log wins), and a missing primary file
is recreated from the log with its type's starting body.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .domain import Domain
from .errors import ExitCode, ForgeError
from .events import EventStore
from .items import (
    Item,
    _write_atomic,
    fold,
    parse_item_file,
    render_front_matter,
)
from .paths import Layout
from .versions import FRONT_MATTER_SCHEMA_VERSION

INDEX_SCHEMA = 2
_ID = re.compile(r"^([A-Z]+)-(\d+)$")

_DDL = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE items (
    id TEXT PRIMARY KEY,
    prefix TEXT NOT NULL,
    number INTEGER NOT NULL,
    type TEXT NOT NULL,
    title TEXT NOT NULL,
    state TEXT NOT NULL,
    path TEXT NOT NULL,
    created TEXT NOT NULL,
    assignee TEXT,
    fields TEXT NOT NULL,
    archive_sha256 TEXT
);
CREATE INDEX items_by_type ON items (type);
CREATE INDEX items_by_state ON items (state);
"""


def _order(item_id: str) -> tuple[str, int]:
    match = _ID.match(item_id)
    return (match.group(1), int(match.group(2))) if match else (item_id, 0)


@dataclass(frozen=True)
class Repair:
    """What ``reindex`` changed in the item files."""

    states_fixed: tuple[str, ...] = ()
    files_recreated: tuple[str, ...] = ()
    archives_damaged: tuple[str, ...] = ()  # missing or not matching the logged hash


class Index:
    """Queries over a project's items, served from ``.index.sqlite``."""

    def __init__(self, layout: Layout, domain: Domain) -> None:
        self.layout = layout
        self.domain = domain
        self.store = EventStore(layout, domain)

    # ------------------------------------------------------------ freshness

    def _stored_tip(self) -> tuple[int, str] | None:
        if not self.layout.index.exists():
            return None
        try:
            with closing(sqlite3.connect(f"file:{self.layout.index}?mode=ro", uri=True)) as db:
                rows = dict(db.execute("SELECT key, value FROM meta").fetchall())
        except sqlite3.DatabaseError:
            return None
        if rows.get("schema") != str(INDEX_SCHEMA):
            return None
        return int(rows.get("size", "-1")), rows.get("last_hash", "")

    def is_fresh(self) -> bool:
        """Whether the index matches the log as it is now."""
        return self._stored_tip() == self.store.tip()

    def rebuild(self) -> int:
        """Replay the log into a new index file. Returns the number of items."""
        tip = self.store.tip()
        items = fold(self.store.events(), self.domain)
        self.layout.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.layout.state, prefix=".index.", suffix=".tmp")
        os.close(fd)
        try:
            with closing(sqlite3.connect(tmp)) as db:
                db.executescript(_DDL)
                db.executemany(
                    "INSERT INTO meta (key, value) VALUES (?, ?)",
                    [("schema", str(INDEX_SCHEMA)), ("size", str(tip[0])), ("last_hash", tip[1])],
                )
                db.executemany(
                    "INSERT INTO items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            i.id,
                            *_order(i.id),
                            i.type,
                            i.title,
                            i.state,
                            i.path,
                            i.created,
                            i.assignee,
                            json.dumps(dict(i.fields), sort_keys=True),
                            i.archive_sha256,
                        )
                        for i in items.values()
                    ],
                )
                db.commit()
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.layout.index)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return len(items)

    def ensure(self) -> None:
        """Rebuild if the log has changed since the index was built."""
        if not self.is_fresh():
            self.rebuild()

    # ------------------------------------------------------------ queries

    def items(
        self,
        *,
        type_name: str | None = None,
        state: str | None = None,
        where: Mapping[str, str] | None = None,
        parent: str | None = None,
        open_only: bool = False,
    ) -> list[Item]:
        """Items in ID order, filtered.

        ``where`` keeps items whose front-matter fields equal the given values;
        ``parent`` keeps the children of one item; ``open_only`` keeps items a
        workflow still works on.
        """
        self.ensure()
        sql = (
            "SELECT id, type, title, state, path, created, assignee, fields, archive_sha256"
            " FROM items"
        )
        clauses: list[str] = []
        args: list[Any] = []
        if type_name is not None:
            clauses.append("type = ?")
            args.append(type_name)
        if state is not None:
            clauses.append("state = ?")
            args.append(state)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY prefix, number"
        with closing(sqlite3.connect(f"file:{self.layout.index}?mode=ro", uri=True)) as db:
            rows = db.execute(sql, args).fetchall()
        found = [
            Item(
                id=row[0],
                type=row[1],
                title=row[2],
                state=row[3],
                path=row[4],
                created=row[5],
                assignee=row[6],
                fields=json.loads(row[7]),
                archive_sha256=row[8],
            )
            for row in rows
        ]
        for name, value in (where or {}).items():
            found = [i for i in found if i.fields.get(name) == value]
        if parent is not None:
            found = [i for i in found if self.domain.parent_id(i.type, i.fields) == parent]
        if open_only:
            found = [i for i in found if self._is_open(i)]
        return found

    def _is_open(self, item: Item) -> bool:
        workflow = self.domain.workflows.get(item.type)
        return workflow.is_open(item.state) if workflow is not None else True

    # ------------------------------------------------------------ repair

    def reindex(self) -> Repair:
        """Rebuild the index and make every item file agree with the log."""
        self.rebuild()
        fixed: list[str] = []
        recreated: list[str] = []
        damaged: list[str] = []
        for item in fold(self.store.events(), self.domain).values():
            path = self.layout.state / item.path
            if item.archived:
                # A rollup cannot be rebuilt from the log: report it, never rewrite it.
                if not path.is_file() or (
                    hashlib.sha256(path.read_bytes()).hexdigest() != item.archive_sha256
                ):
                    damaged.append(item.id)
                continue
            if not path.is_file():
                _write_atomic(path, self._fresh_file(item))
                recreated.append(item.id)
                continue
            front, body = parse_item_file(path.read_text(encoding="utf-8"), self.domain, str(path))
            if front["state"] != item.state or front["title"] != item.title:
                front["state"] = item.state
                front["title"] = item.title
                _write_atomic(path, render_front_matter(front, self.domain) + body)
                fixed.append(item.id)
        return Repair(tuple(fixed), tuple(recreated), tuple(damaged))

    def _fresh_file(self, item: Item) -> str:
        try:
            body = self.domain.item_type(item.type).body
        except KeyError:
            body = "# {id} — {title}\n"
        front = {
            "schema": FRONT_MATTER_SCHEMA_VERSION,
            "id": item.id,
            "title": item.title,
            "type": item.type,
            "state": item.state,
            **{k: v.default for k, v in self.domain.item_schema.items()},
            **dict(item.fields),
            "created": item.created,
        }
        return (
            render_front_matter(front, self.domain)
            + "\n"
            + body.format(id=item.id, title=item.title)
        )


def replay(events: Iterable[Mapping[str, Any]], domain: Domain) -> Sequence[Item]:
    """Every item in ID order, straight from the log (what the index must equal)."""
    return sorted(fold(events, domain).values(), key=lambda i: _order(i.id))


def require_type(domain: Domain, type_name: str | None) -> None:
    """USAGE error for an unknown ``--type``."""
    if type_name is not None and type_name not in {t.name for t in domain.item_types}:
        raise ForgeError(ExitCode.USAGE, "unknown_type", f"{type_name!r} is not an item type")
