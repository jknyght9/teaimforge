# SPDX-License-Identifier: Apache-2.0
"""Work items: IDs, primary files with front-matter, and the events about them.

The event log is the record. An item's front-matter mirrors what the log says
(ID, type, title, state) plus fields the domain declares (``Domain.item_schema``),
so it can always be rebuilt. The body below the front-matter belongs to the
roles that work on the item.

Writes happen inside one store transaction, in this order: read the log,
allocate, append the event, then write the file. If the process dies after the
append, the item exists and its file can be regenerated from the log.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import yaml

from .autonomy import require_go
from .domain import OPERATOR, Domain, ItemType
from .errors import ExitCode, ForgeError
from .escalations import raise_in
from .events import EventStore, Transaction
from .identity import Identity
from .paths import Layout
from .schema import Field, validate
from .upgrade import upgrade
from .versions import FRONT_MATTER_SCHEMA_VERSION
from .walls import enforce_item_write
from .workflow import (
    PARKED,
    RESERVED_STATES,
    CheckContext,
    Workflow,
    apply_overrides,
    decide,
)

MAX_TITLE = 80
MAX_NOTE = 2000

_ID = re.compile(r"^([A-Z]+)-(\d{4,})$")
_FENCE = "---\n"


def format_id(prefix: str, number: int) -> str:
    """``FEAT-0007``; numbers past 9999 use as many digits as they need."""
    return f"{prefix}-{number:04d}"


def parse_id(item_id: str) -> tuple[str, int]:
    """``("FEAT", 7)`` for ``FEAT-0007``; ``USAGE`` error if malformed."""
    match = _ID.match(item_id)
    if not match:
        raise ForgeError(
            ExitCode.USAGE, "invalid_id", f"{item_id!r} is not an item ID like FEAT-0001"
        )
    return match.group(1), int(match.group(2))


def check_title(title: str) -> str:
    """A title, trimmed: 1-80 characters on one line."""
    trimmed = title.strip()
    if not trimmed or len(trimmed) > MAX_TITLE or "\n" in trimmed or "\r" in trimmed:
        raise ForgeError(
            ExitCode.USAGE,
            "invalid_title",
            f"titles are 1-{MAX_TITLE} characters on one line; got {len(trimmed)}",
        )
    return trimmed


@dataclass(frozen=True)
class Item:
    """An item as the event log describes it."""

    id: str
    type: str
    title: str
    state: str
    path: str  # primary file, relative to the state folder
    created: str  # UTC date, YYYY-MM-DD
    fields: Mapping[str, Any] = field(default_factory=dict)
    assignee: str | None = None
    archive_sha256: str | None = None  # set once the item is rolled up (archive.py)

    @property
    def archived(self) -> bool:
        """Whether the item is now one archive file, frozen."""
        return self.archive_sha256 is not None

    def label(self) -> str:
        """``ID — title``, the form every human-facing reference uses."""
        return f"{self.id} — {self.title}"

    def as_dict(self) -> dict[str, Any]:
        """For ``--json`` output."""
        return {
            "id": self.id,
            "type": self.type,
            "title": self.title,
            "state": self.state,
            "path": self.path,
            "created": self.created,
            "assignee": self.assignee,
            **dict(self.fields),
        }


def fold(events: Iterable[Mapping[str, Any]], domain: Domain) -> dict[str, Item]:
    """Every item, derived from the log (CONTRACT §5.4). Unknown events are ignored."""
    items: dict[str, Item] = {}
    for event in events:
        item_id = event.get("item")
        kind = event["type"]
        data = event.get("data", {})
        if kind == "created" and isinstance(item_id, str):
            initial = next(
                (t.initial_state for t in domain.item_types if t.name == data.get("kind")),
                "INTAKE",
            )
            items[item_id] = Item(
                id=item_id,
                type=data.get("kind", ""),
                title=event["title"],
                state=initial,
                path=data.get("path", ""),
                created=event["ts"][:10],
                fields={k: data[k] for k in domain.item_schema if k in data},
            )
        elif isinstance(item_id, str) and item_id in items:
            current = items[item_id]
            if kind == "renamed":
                items[item_id] = replace(current, title=data["to"])
            elif kind == "state":
                items[item_id] = replace(
                    current,
                    state=data["to"],
                    path=data.get("path", current.path),
                    archive_sha256=data.get("sha256", current.archive_sha256),
                )
            elif kind == "assigned":
                items[item_id] = replace(current, assignee=data["role"])
    return items


def check_parent(
    domain: Domain,
    item_type: ItemType,
    values: Mapping[str, Any],
    events: Iterable[Mapping[str, Any]],
) -> None:
    """Refuse a new item whose parent is missing, of the wrong type, or archived."""
    parent = item_type.parent
    if parent is None:
        return
    parent_id = values.get(parent.field)
    if not parent_id:
        if parent.required:
            raise ForgeError(
                ExitCode.USAGE,
                "parent_required",
                f"{parent.field} is required for {item_type.name} items "
                f"(of type {' or '.join(parent.types)})",
            )
        return
    parse_id(str(parent_id))
    found = fold(events, domain).get(str(parent_id))
    if found is None:
        raise ForgeError(ExitCode.NOT_FOUND, "item_not_found", f"no item {parent_id}")
    if found.type not in parent.types:
        raise ForgeError(
            ExitCode.USAGE,
            "parent_type",
            f"{found.label()} is of type {found.type}; the {parent.field} of "
            f"{item_type.name} items must be of type {' or '.join(parent.types)}",
        )
    refuse_archived(found)


def children_of(domain: Domain, items: Mapping[str, Item], parent_id: str) -> list[Item]:
    """Items whose parent is ``parent_id``, in ID order."""
    return [i for _, i in sorted(items.items()) if domain.parent_id(i.type, i.fields) == parent_id]


def refuse_archived(item: Item) -> None:
    """REFUSED: an archived item is frozen."""
    if item.archived:
        raise ForgeError(
            ExitCode.REFUSED, "item_archived", f"{item.label()} is archived at {item.path}"
        )


def next_id(events: Iterable[Mapping[str, Any]], prefix: str) -> str:
    """The next ID for ``prefix``: one past the highest ever created. Never reused."""
    highest = 0
    for event in events:
        item_id = event.get("item")
        if event["type"] == "created" and isinstance(item_id, str):
            match = _ID.match(item_id)
            if match and match.group(1) == prefix:
                highest = max(highest, int(match.group(2)))
    return format_id(prefix, highest + 1)


def _parked_from(events: Iterable[Mapping[str, Any]], item_id: str) -> str | None:
    """The state an item was in when it was last parked."""
    found = None
    for event in events:
        data = event.get("data", {})
        if event["type"] == "state" and event.get("item") == item_id and data.get("to") == PARKED:
            found = data.get("from")
    return found


# ------------------------------------------------------------------ front-matter


def _scalar(value: Any) -> str:
    # JSON scalars and flow sequences are valid YAML, and stable to diff.
    return json.dumps(value, ensure_ascii=False)


def render_front_matter(values: Mapping[str, Any], domain: Domain) -> str:
    """Front-matter text in contract order: core keys, the domain's, then ``created``."""
    order = ["schema", "id", "title", "type", "state", *domain.item_schema, "created"]
    lines = [f"{key}: {_scalar(values[key])}" for key in order if key in values]
    return _FENCE + "\n".join(lines) + "\n" + _FENCE


def _front_matter_schema(domain: Domain) -> Field:
    children: dict[str, Field] = {
        "schema": Field("int", required=True),
        "id": Field("str", required=True),
        "title": Field("str", required=True),
        "type": Field("enum", required=True, choices=tuple(t.name for t in domain.item_types)),
        "state": Field("str", required=True),
        **domain.item_schema,
        "created": Field("str", required=True),
    }
    return Field("section", children=children)


def parse_item_file(text: str, domain: Domain, where: str) -> tuple[dict[str, Any], str]:
    """``(front_matter, body)``. Malformed or unknown keys are DATA errors."""
    raw, body = split_front_matter(text, where)
    raw = upgrade("front_matter", raw, domain, where)
    try:
        values = validate(raw, _front_matter_schema(domain), "")
    except ForgeError as err:
        raise ForgeError(ExitCode.DATA, "front_matter_invalid", f"{where}: {err.detail}") from err
    if values["schema"] != FRONT_MATTER_SCHEMA_VERSION:
        newer = values["schema"] > FRONT_MATTER_SCHEMA_VERSION
        hint = "; upgrade to a newer release" if newer else ""
        raise ForgeError(
            ExitCode.DATA,
            "front_matter_invalid",
            f"{where}: unsupported front-matter schema {values['schema']!r}{hint}",
        )
    return values, body


def split_front_matter(text: str, where: str) -> tuple[Any, str]:
    """``(raw front-matter as parsed YAML, body)``, not yet validated or upgraded."""
    if not text.startswith(_FENCE):
        raise ForgeError(ExitCode.DATA, "front_matter_invalid", f"{where}: no front-matter")
    end = text.find("\n" + _FENCE, len(_FENCE) - 1)
    if end == -1:
        raise ForgeError(
            ExitCode.DATA, "front_matter_invalid", f"{where}: front-matter is not closed"
        )
    block = text[len(_FENCE) : end + 1]
    body = text[end + 1 + len(_FENCE) :]
    try:
        return yaml.safe_load(block), body
    except yaml.YAMLError as exc:
        raise ForgeError(ExitCode.DATA, "front_matter_invalid", f"{where}: {exc}") from exc


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# ------------------------------------------------------------------ the API


class Items:
    """Create, rename and assign items as one pinned identity."""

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
        self.config: Mapping[str, Any] = config if config is not None else {}
        self.store = EventStore(layout, domain)

    def workflow(self, type_name: str) -> Workflow:
        """The item type's workflow, with this project's stricter overrides applied."""
        overrides = self.config.get("workflows") or {}
        workflows = apply_overrides(
            self.domain.workflows, overrides, self.domain.all_checks, self.domain
        )
        if type_name not in workflows:
            raise ForgeError(
                ExitCode.USAGE, "no_workflow", f"{self.domain.title} has no {type_name} workflow"
            )
        return workflows[type_name]

    def all(self) -> dict[str, Item]:
        """Every item, from the log."""
        return fold(self.store.events(), self.domain)

    def get(self, item_id: str) -> Item:
        """One item; NOT_FOUND if the log has never created it."""
        return self.get_from(self.store.events(), item_id)

    def get_from(self, events: Iterable[Mapping[str, Any]], item_id: str) -> Item:
        """One item from ``events`` (for callers inside a transaction)."""
        parse_id(item_id)
        item = fold(events, self.domain).get(item_id)
        if item is None:
            raise ForgeError(ExitCode.NOT_FOUND, "item_not_found", f"no item {item_id}")
        return item

    def file(self, item: Item) -> Path:
        """The item's primary file."""
        return self.layout.state / item.path

    def _who(self) -> Identity:
        if self.identity is None:
            raise ForgeError(ExitCode.INTERNAL, "no_identity", "item writes need an identity")
        return self.identity

    def _type(self, name: str) -> ItemType:
        try:
            return self.domain.item_type(name)
        except KeyError:
            known = ", ".join(t.name for t in self.domain.item_types)
            raise ForgeError(
                ExitCode.USAGE, "unknown_type", f"{name!r} is not an item type ({known})"
            ) from None

    def create(self, type_name: str, title: str, fields: Mapping[str, Any]) -> Item:
        """Allocate the next ID, write ``created``, and write the primary file."""
        who = self._who()
        item_type = self._type(type_name)
        title = check_title(title)
        try:
            values = validate(dict(fields), Field("section", children=self.domain.item_schema), "")
        except ForgeError as err:
            raise ForgeError(ExitCode.USAGE, "invalid_field", err.detail) from err
        with self.store.transaction() as tx:
            enforce_item_write(tx, self.domain, who, item_type.name, f"new {item_type.name}")
            events = list(tx.events())
            check_parent(self.domain, item_type, values, events)
            item_id = next_id(events, item_type.prefix)
            path = item_type.path.format(id=item_id)
            target = self.layout.state / path
            if target.exists():
                raise ForgeError(
                    ExitCode.CONFLICT,
                    "item_file_exists",
                    f"{target} already exists but the log has no {item_id}; "
                    "move it aside or run reindex",
                )
            data = {"kind": item_type.name, "path": path}
            data.update({k: v for k, v in values.items() if v is not None})
            event = tx.append(
                "created",
                actor=who.role,
                session=who.session,
                data=data,
                item=item_id,
                title=title,
            )
            item = Item(
                id=item_id,
                type=item_type.name,
                title=title,
                state=item_type.initial_state,
                path=path,
                created=event["ts"][:10],
                fields={k: v for k, v in values.items() if v is not None},
            )
            front = {
                "schema": FRONT_MATTER_SCHEMA_VERSION,
                "id": item_id,
                "title": title,
                "type": item_type.name,
                "state": item.state,
                **values,
                "created": item.created,
            }
            body = item_type.body.format(id=item_id, title=title)
            _write_atomic(target, render_front_matter(front, self.domain) + "\n" + body)
        return item

    def rename(self, item_id: str, title: str) -> tuple[Item, str]:
        """Write ``renamed`` and update the file's title. Returns ``(item, old_title)``."""
        who = self._who()
        title = check_title(title)
        with self.store.transaction() as tx:
            item = fold(tx.events(), self.domain).get(item_id)
            if item is None:
                parse_id(item_id)
                raise ForgeError(ExitCode.NOT_FOUND, "item_not_found", f"no item {item_id}")
            enforce_item_write(tx, self.domain, who, item.type, item_id)
            refuse_archived(item)
            if title == item.title:
                return item, item.title
            target = self.file(item)
            front, body = self._read(target)
            tx.append(
                "renamed",
                actor=who.role,
                session=who.session,
                data={"from": item.title, "to": title},
                item=item_id,
                title=title,
            )
            front["title"] = title
            _write_atomic(target, render_front_matter(front, self.domain) + body)
        return replace(item, title=title), item.title

    def assign(self, item_id: str, role: str, task: str | None = None) -> Item:
        """Write ``assigned``. Only the domain's team roles take assignments."""
        who = self._who()
        if role not in self.domain.roles:
            raise ForgeError(
                ExitCode.USAGE,
                "unknown_role",
                f"{role!r} cannot be assigned work. Roles: {', '.join(self.domain.roles)}.",
            )
        with self.store.transaction() as tx:
            item = fold(tx.events(), self.domain).get(item_id)
            if item is None:
                parse_id(item_id)
                raise ForgeError(ExitCode.NOT_FOUND, "item_not_found", f"no item {item_id}")
            enforce_item_write(tx, self.domain, who, item.type, item_id)
            refuse_archived(item)
            data: dict[str, Any] = {"role": role}
            if task:
                data["task"] = task
            tx.append(
                "assigned",
                actor=who.role,
                session=who.session,
                data=data,
                item=item_id,
                title=item.title,
            )
        return replace(item, assignee=role)

    def move(
        self,
        item_id: str,
        target: str,
        note: str | None = None,
        today: date | None = None,
    ) -> tuple[Item, str]:
        """Write a ``state`` event if the workflow allows it. Returns ``(item, old_state)``.

        Refusals exit 2 with the workflow's reason: ``transition_not_allowed``,
        ``gate_not_ruled``, ``condition_unmet``, ``condition_unavailable`` or
        ``use_command``.
        """
        who = self._who()
        note = note.strip() if note else None
        if note is not None and (not note or len(note) > MAX_NOTE):
            raise ForgeError(ExitCode.USAGE, "invalid_note", f"notes are 1-{MAX_NOTE} characters")
        with self.store.transaction() as tx:
            events = list(tx.events())
            item = fold(events, self.domain).get(item_id)
            if item is None:
                parse_id(item_id)
                raise ForgeError(ExitCode.NOT_FOUND, "item_not_found", f"no item {item_id}")
            current = item.state
            if target == current:
                raise ForgeError(
                    ExitCode.USAGE, "already_in_state", f"{item.label()} is already {current}"
                )
            if target in RESERVED_STATES and note is None:
                raise ForgeError(
                    ExitCode.USAGE, "note_required", f"moving to {target} needs --note"
                )
            parked_from = _parked_from(events, item_id) if current == PARKED else None
            ctx = CheckContext(
                item=item,
                events=events,
                config=self.config,
                today=today or datetime.now(UTC).date(),
                domain=self.domain,
            )
            decision = decide(
                self.workflow(item.type),
                ctx,
                current,
                target,
                checks=self.domain.all_checks,
                parked_from=parked_from,
            )
            if not decision.allowed:
                code = ExitCode.USAGE if decision.reason == "unknown_state" else ExitCode.REFUSED
                raise ForgeError(code, decision.reason, f"{item.label()}: {decision.detail}")
            self._check_entry_limit(tx, events, who, item, target)
            self._check_tokens(tx, events, who, item, target)
            go = require_go(tx, events, self.config, who, item, target)
            path = self.file(item)
            front, body = self._read(path)
            data: dict[str, Any] = {"from": current, "to": target}
            if note:
                data["note"] = note
            if decision.gate:
                data["gate"] = decision.gate
            if go:
                data["go"] = go
            tx.append(
                "state",
                actor=who.role,
                session=who.session,
                data=data,
                item=item_id,
                title=item.title,
            )
            front["state"] = target
            _write_atomic(path, render_front_matter(front, self.domain) + body)
        return replace(item, state=target), current

    def _check_tokens(
        self,
        tx: Transaction,
        events: list[dict[str, Any]],
        who: Identity,
        item: Item,
        target: str,
    ) -> None:
        """Under ``limits.budget_mode: enforce``, an item past its tokens stays put."""
        from .runs import enforcing, item_tokens  # noqa: PLC0415 - runs imports this module

        if who.role == OPERATOR or target == PARKED or not enforcing(self.config):
            return
        limit = int((self.config.get("limits") or {}).get("tokens_per_item") or 0)
        used = item_tokens(events, item.id)
        if not limit or used <= limit:
            return
        esc = raise_in(
            tx,
            events,
            who,
            f"budget:{item.id}:tokens",
            f"{item.id} has used {used} tokens, past limits.tokens_per_item ({limit})",
            item,
        )
        raise ForgeError(
            ExitCode.REFUSED,
            "budget_exhausted",
            f"{item.label()} has used {used} tokens, past limits.tokens_per_item ({limit}), "
            f"and limits.budget_mode is enforce; escalated as {esc.id}. Carry on with other work.",
        )

    def _check_entry_limit(
        self,
        tx: Transaction,
        events: list[dict[str, Any]],
        who: Identity,
        item: Item,
        target: str,
    ) -> None:
        """Refuse (and escalate) a move into a state the item has entered too often."""
        key = self.domain.entry_limits.get(target)
        if key is None or who.role == OPERATOR:
            return
        limit = int((self.config.get("limits") or {}).get(key) or 0)
        entered = sum(
            1
            for e in events
            if e.get("type") == "state" and e.get("item") == item.id and e["data"]["to"] == target
        )
        if not limit or entered < limit:
            return
        esc = raise_in(
            tx,
            events,
            who,
            f"limit:{item.id}:{target}",
            f"{item.id} has entered {target} {entered} times (limits.{key} is {limit}); "
            "it needs your decision",
            item,
        )
        raise ForgeError(
            ExitCode.REFUSED,
            "limit_reached",
            f"{item.label()} has entered {target} {entered} times, the limit "
            f"(limits.{key}); escalated as {esc.id}. Carry on with other work.",
        )

    def _read(self, path: Path) -> tuple[dict[str, Any], str]:
        if not path.is_file():
            raise ForgeError(
                ExitCode.DATA,
                "item_file_missing",
                f"{path} is missing; run reindex to regenerate it from the log",
            )
        return parse_item_file(path.read_text(encoding="utf-8"), self.domain, str(path))
