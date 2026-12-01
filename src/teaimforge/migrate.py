# SPDX-License-Identifier: Apache-2.0
"""Migrate: rewrite older records at the current schema versions, once.

Readers already upgrade old records as they read them (``upgrade.py``), so
nothing breaks before a migration runs; ``migrate`` makes the upgrade
permanent. It is the only command that rewrites the event log, so it:

- is operator-only and holds the store lock throughout;
- copies every file it will change into ``migrations/<UTC time>/`` first;
- rewrites the log with the same event IDs and timestamps and a fresh hash
  chain, replacing the file atomically;
- rewrites item front-matter and ``config.yaml`` (comments in an old
  ``config.yaml`` are not kept; the copy has them);
- appends a ``migrated`` event naming the backup and the old log's last hash,
  so the old chain can still be checked against the new one.

Archive rollups are never rewritten (the log records their hash); they are
upgraded each time they are read.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .config import parse_config
from .domain import OPERATOR, Domain
from .errors import ExitCode, ForgeError
from .events import GENESIS_PREV, EventStore, check_envelope, line_hash, serialize
from .identity import Identity
from .items import Items, _write_atomic, parse_item_file, render_front_matter, split_front_matter
from .paths import Layout
from .upgrade import upgrade, version_of
from .versions import RETIRED_FILES, VERSIONED

MIGRATIONS_DIR = "migrations"


@dataclass(frozen=True)
class Plan:
    """What is older than the current schema versions."""

    events: int = 0  # events below the current version
    oldest: Mapping[str, int] = field(default_factory=dict)  # kind → oldest version found
    items: tuple[tuple[str, str], ...] = ()  # (item ID, path relative to the state folder)
    config: bool = False
    retired: tuple[str, ...] = ()  # generated files a core change retired, still present

    @property
    def empty(self) -> bool:
        return not (self.events or self.items or self.config or self.retired)

    def as_dict(self) -> dict[str, Any]:
        return {
            "events": self.events,
            "items": [i for i, _ in self.items],
            "config": self.config,
            "retired": list(self.retired),
            "oldest": dict(self.oldest),
            "current": {kind: version for kind, (_, version) in VERSIONED.items()},
        }


@dataclass(frozen=True)
class Migrated:
    """What ``migrate`` did."""

    plan: Plan
    backup: str | None = None  # relative to the state folder

    def as_dict(self) -> dict[str, Any]:
        return {**self.plan.as_dict(), "backup": self.backup}


class Migrator:
    def __init__(
        self,
        layout: Layout,
        domain: Domain,
        identity: Identity | None = None,
        config: Mapping[str, Any] | None = None,
    ) -> None:
        self.layout = layout
        self.domain = domain
        self.identity = identity
        self.store = EventStore(layout, domain)
        self.config = config

    # ---------------------------------------------------------------- plan

    def plan(self) -> Plan:
        """What a migration would change. Read-only."""
        oldest: dict[str, int] = {}

        def note(kind: str, record: Any) -> bool:
            version = version_of(kind, record)
            if version is None or version >= VERSIONED[kind][1]:
                return False
            oldest[kind] = min(version, oldest.get(kind, version))
            return True

        events = 0
        for number, raw in self.store.lines():
            try:
                record = json.loads(raw)
            except ValueError as exc:
                raise ForgeError(ExitCode.DATA, "event_invalid", f"line {number}: {exc}") from exc
            events += note("events", record)
        items: list[tuple[str, str]] = []
        for item in Items(self.layout, self.domain, self.identity, self.config).all().values():
            path = self.layout.state / item.path
            if item.archived or not path.is_file():
                continue  # rollups are frozen; reindex recreates a missing file
            raw, _ = split_front_matter(path.read_text(encoding="utf-8"), str(path))
            if note("front_matter", raw):
                items.append((item.id, item.path))
        config = False
        if self.layout.config.is_file():
            try:
                raw = yaml.safe_load(self.layout.config.read_text(encoding="utf-8"))
            except yaml.YAMLError as exc:
                raise ForgeError(
                    ExitCode.DATA, "config_parse", f"{self.layout.config}: {exc}"
                ) from exc
            config = note("config", raw)
        retired = tuple(f for f in RETIRED_FILES if (self.layout.state / f).is_file())
        return Plan(events, oldest, tuple(items), config, retired)

    # ----------------------------------------------------------------- run

    def run(self, now: datetime | None = None) -> Migrated:
        """Back up, rewrite and record. Operator only; nothing to do is not an error."""
        who = self.identity
        if who is None or who.role != OPERATOR:
            raise ForgeError(
                ExitCode.REFUSED, "role_not_allowed", "only the operator migrates project data"
            )
        with self.store.transaction() as tx:
            plan = self.plan()
            if plan.empty:
                return Migrated(plan)
            stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%S%fZ")
            backup = f"{MIGRATIONS_DIR}/{stamp}"
            self._back_up(plan, self.layout.state / backup)
            old_tip = self.store.tip()[1]
            if plan.events:
                self._rewrite_log()
            for item_id, rel in plan.items:
                path = self.layout.state / rel
                values, body = parse_item_file(
                    path.read_text(encoding="utf-8"), self.domain, f"{item_id} ({rel})"
                )
                _write_atomic(path, render_front_matter(values, self.domain) + body)
            if plan.config:
                self._rewrite_config(backup)
            for rel in plan.retired:
                (self.layout.state / rel).unlink()
                with contextlib.suppress(OSError):  # the folder may hold other files
                    (self.layout.state / rel).parent.rmdir()
            tx.append(
                "migrated",
                actor=who.role,
                session=who.session,
                data={**plan.as_dict(), "backup": backup, "old_tip": old_tip},
            )
        return Migrated(plan, backup)

    # ------------------------------------------------------------ internals

    def _back_up(self, plan: Plan, target: Path) -> None:
        target.mkdir(mode=0o700, parents=True)
        files = [self.layout.events.name] if plan.events else []
        files += [rel for _, rel in plan.items]
        files += [self.layout.config.name] if plan.config else []
        files += list(plan.retired)
        for rel in files:
            dest = target / rel
            dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copy2(self.layout.state / rel, dest)
            os.chmod(dest, 0o600)

    def _rewrite_log(self) -> None:
        prev = GENESIS_PREV
        lines: list[bytes] = []
        for number, raw in self.store.lines():
            event = upgrade("events", json.loads(raw), self.domain, f"line {number}")
            event["prev"] = prev
            try:
                check_envelope(event)
            except ValueError as exc:  # pragma: no cover - plan() has read every event already
                raise ForgeError(
                    ExitCode.DATA, "migration_invalid", f"line {number} after migration: {exc}"
                ) from exc
            line = serialize(event)
            lines.append(line)
            prev = line_hash(line)
        path = self.layout.events
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(b"".join(line + b"\n" for line in lines))
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def _rewrite_config(self, backup: str) -> None:
        path = self.layout.config
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        data = upgrade("config", raw, self.domain, str(path))
        header = (
            f"# Migrated by {self.domain.name} migrate; the original, with its comments,\n"
            f"# is {backup}/{path.name}.\n"
        )
        text = header + yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
        parse_config(text, self.domain, path)  # never write a config that will not load
        _write_atomic(path, text)
