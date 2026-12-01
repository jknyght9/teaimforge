# SPDX-License-Identifier: Apache-2.0
"""Archive: roll a closed item's folder up into one file and remove the folder.

An item is archivable when its workflow has a transition into the archived
state made ``via: archive`` from the state it is in (usually ``DONE`` and
``ABANDONED``). The rollup, ``archive/<ID>.md``, holds the item's front-matter,
its record from the log (history, gates, findings, insights) and every file from
its folder, each in its own fenced block.

The rollup cannot be rebuilt from the log, so the order differs from other
writes. Inside one store transaction:

1. write ``archive/<ID>.md`` (atomically);
2. append the ``state`` event, carrying the new path and the file's SHA-256;
3. remove the item's folder.

A crash after 1 leaves the item unarchived and the next run overwrites the
rollup. A crash after 2 leaves the folder behind; the next run checks the
rollup against its recorded hash and finishes the removal.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from .domain import OPERATOR, ORCHESTRATOR, Domain
from .errors import ExitCode, ForgeError
from .events import EventStore
from .identity import Identity
from .items import (
    Item,
    Items,
    _write_atomic,
    fold,
    render_front_matter,
)
from .paths import Layout
from .versions import FRONT_MATTER_SCHEMA_VERSION
from .views import ItemView, describe_item
from .walls import enforce_item_write
from .workflow import CheckContext, decide

VIA = "archive"
ARCHIVE_DIR = "archive"
_DASH = " \u2014 "


@dataclass(frozen=True)
class Archived:
    """What ``archive`` did."""

    item: Item
    previous_state: str
    removed: str  # the folder or file taken away, relative to the state folder
    files: tuple[str, ...]  # files rolled up, relative to the removed folder
    finished: bool = False  # True: an earlier interrupted run was completed

    def as_dict(self) -> dict[str, Any]:
        return {
            **self.item.as_dict(),
            "previous_state": self.previous_state,
            "removed": self.removed,
            "files": list(self.files),
            "finished": self.finished,
        }


def archive_path(item_id: str) -> str:
    """``archive/FEAT-0001.md``, relative to the state folder."""
    return f"{ARCHIVE_DIR}/{item_id}.md"


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _cell(text: object) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _fence(text: str) -> str:
    """A backtick fence longer than any run of backticks in ``text``."""
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


class Archiver:
    """Archive items as one pinned identity."""

    def __init__(
        self,
        layout: Layout,
        domain: Domain,
        identity: Identity,
        config: Mapping[str, Any] | None = None,
    ) -> None:
        self.layout = layout
        self.domain = domain
        self.identity = identity
        self.items = Items(layout, domain, identity, config)
        self.store = EventStore(layout, domain)

    def may_archive(self, role: str) -> bool:
        return role in (ORCHESTRATOR, OPERATOR, *self.domain.archivers)

    def archive(self, item_id: str, today: date | None = None) -> Archived:
        """Roll up ``item_id`` and remove its folder; REFUSED unless it is closed."""
        who = self.identity
        if not self.may_archive(who.role):
            allowed = ", ".join((ORCHESTRATOR, OPERATOR, *self.domain.archivers))
            raise ForgeError(
                ExitCode.REFUSED, "role_not_allowed", f"only {allowed} may archive items"
            )
        with self.store.transaction() as tx:
            events = list(tx.events())
            item = self.items.get_from(events, item_id)
            enforce_item_write(tx, self.domain, who, item.type, item_id)
            if item.archived:
                return self._finish(events, item)
            workflow = self.items.workflow(item.type)
            edges = [e for e in workflow.via_edges(VIA) if e.source == item.state]
            if not edges:
                sources = sorted({e.source for e in workflow.via_edges(VIA)})
                raise ForgeError(
                    ExitCode.REFUSED,
                    "not_archivable",
                    f"{item.label()} is {item.state}; a {item.type} is archived from "
                    f"{' or '.join(sources) or 'no state'}",
                )
            target = edges[0].target
            ctx = CheckContext(
                item=item,
                events=events,
                config=self.items.config,
                today=today or datetime.now(UTC).date(),
                domain=self.domain,
            )
            decision = decide(
                workflow, ctx, item.state, target, checks=self.domain.all_checks, via=VIA
            )
            if not decision.allowed:
                raise ForgeError(
                    ExitCode.REFUSED, decision.reason, f"{item.label()}: {decision.detail}"
                )
            removed, files = self._contents(item)
            view = describe_item(events, self.domain, item_id)
            rollup = self.layout.state / archive_path(item_id)
            _write_atomic(rollup, self._render(view, target, removed, files, ctx.today))
            data: dict[str, Any] = {
                "from": item.state,
                "to": target,
                "path": archive_path(item_id),
                "was": item.path,
                "sha256": sha256_file(rollup),
            }
            if decision.gate:
                data["gate"] = decision.gate
            tx.append(
                "state",
                actor=who.role,
                session=who.session,
                data=data,
                item=item_id,
                title=item.title,
            )
            self._remove(removed)
        archived = fold(self.store.events(), self.domain)[item_id]
        return Archived(archived, item.state, removed, tuple(files))

    # ------------------------------------------------------------ internals

    def _finish(self, events: Sequence[Mapping[str, Any]], item: Item) -> Archived:
        """An archived item whose folder survived an interrupted run."""
        record = next(
            e
            for e in reversed(events)
            if e["type"] == "state" and e.get("item") == item.id and "sha256" in e["data"]
        )
        was = str(record["data"]["was"])
        removed = self._folder_of(item.id, was)
        if not (self.layout.state / removed).exists():
            raise ForgeError(
                ExitCode.USAGE, "already_archived", f"{item.label()} is archived at {item.path}"
            )
        rollup = self.layout.state / item.path
        if not rollup.is_file() or sha256_file(rollup) != item.archive_sha256:
            raise ForgeError(
                ExitCode.DATA,
                "archive_altered",
                f"{rollup} is missing or does not match the log; "
                f"{removed} was kept so nothing is lost",
            )
        self._remove(removed)
        return Archived(item, str(record["data"]["from"]), removed, (), finished=True)

    def _folder_of(self, item_id: str, path: str) -> str:
        """The item's own folder when its file sits in one named for it, else the file."""
        parent = Path(path).parent
        return parent.as_posix() if parent.name == item_id else path

    def _contents(self, item: Item) -> tuple[str, list[str]]:
        removed = self._folder_of(item.id, item.path)
        base = self.layout.state / removed
        if base.is_symlink() or not base.exists():
            raise ForgeError(
                ExitCode.DATA,
                "item_file_missing",
                f"{base} is missing or a link; run reindex before archiving",
            )
        if base.is_file():
            self._check_text(base, base.name)
            return removed, [base.name]
        files: list[str] = []
        for top, dirs, names in os.walk(base, followlinks=False):
            dirs.sort()
            for name in [*dirs, *names]:
                if Path(top, name).is_symlink():
                    rel = Path(top, name).relative_to(base).as_posix()
                    raise ForgeError(
                        ExitCode.DATA,
                        "archive_link",
                        f"{removed}/{rel} is a link; links are not archived. Remove it first",
                    )
            for name in sorted(names):
                rel = Path(top, name).relative_to(base).as_posix()
                self._check_text(Path(top, name), f"{removed}/{rel}")
                files.append(rel)
        primary = Path(item.path).relative_to(removed).as_posix()
        files.sort(key=lambda f: (f != primary, f))
        return removed, files

    @staticmethod
    def _check_text(path: Path, shown: str) -> None:
        try:
            path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            raise ForgeError(
                ExitCode.DATA,
                "archive_binary",
                f"{shown} is not UTF-8 text; only text is archived. Move it out first",
            ) from None

    def _remove(self, removed: str) -> None:
        target = self.layout.state / removed
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink(missing_ok=True)

    def _render(
        self,
        view: ItemView,
        target: str,
        removed: str,
        files: Sequence[str],
        today: date,
    ) -> str:
        item = view.item
        front: dict[str, Any] = {
            "schema": FRONT_MATTER_SCHEMA_VERSION,
            "id": item.id,
            "title": item.title,
            "type": item.type,
            "state": target,
            **{k: v.default for k, v in self.domain.item_schema.items()},
            **dict(item.fields),
            "created": item.created,
        }
        lines = [
            "",
            f"# {item.label()}",
            "",
            f"Archived {today.isoformat()} from `{removed}` by `{self.domain.name} archive`. "
            "Do not edit: the log records this file's hash.",
            "",
            "## History",
            "",
            "| When | By | From | To | Gate | Note |",
            "|---|---|---|---|---|---|",
        ]
        lines += [
            f"| {h['ts'][:16].replace('T', ' ')} | {h['actor']} | {h['from']} | {h['to']} "
            f"| {h.get('gate', '')} | {_cell(h.get('note', ''))} |"
            for h in view.history
        ]
        lines += [
            f"| {today.isoformat()} | {self.identity.role} | {item.state} | {target} | | |",
        ]
        sections: list[tuple[str, list[str]]] = [
            ("Gates", [f"- {g.id}{_DASH}{g.summary}{_DASH}{g.status()}" for g in view.gates]),
            (
                "Findings",
                [
                    f"- {f.id}{_DASH}{f.severity}{_DASH}{f.summary}{_DASH}{f.status()}"
                    for f in view.findings
                ],
            ),
            ("Insights", [f"- {x.label()}" for x in view.insights]),
        ]
        for heading, rows in sections:
            lines += ["", f"## {heading} ({len(rows)})", ""]
            lines += rows or ["None."]
        lines += ["", "## Files", ""]
        base = self.layout.state / removed
        for rel in files:
            path = base if base.is_file() else base / rel
            text = path.read_text(encoding="utf-8")
            fence = _fence(text)
            ending = "" if text.endswith("\n") or not text else "\n"
            lines += [f"### {rel}", "", f"{fence}text", text + ending + fence, ""]
        return render_front_matter(front, self.domain) + "\n".join(lines).rstrip("\n") + "\n"
