# SPDX-License-Identifier: Apache-2.0
"""Escalations: what the team is waiting on the operator for.

The team says it once: opening an escalation whose subject is already open
records nothing new. It then carries on with other work. An escalation closes
when the operator acts (a go-ahead resolves the one asking for it) or resolves
it by hand. Silence is never consent: an escalation on an item that stays open
longer than ``escalation.park_after`` parks the item; nothing is ever approved
by default.

Events (``escalation``): ``data.action`` is ``opened`` (with ``esc_id``,
``subject`` and ``reason``), ``resolved`` or ``parked`` (with ``esc_id`` and a
``note``).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from .domain import OPERATOR, Domain
from .errors import ExitCode, ForgeError
from .events import EventStore, Transaction
from .identity import Identity
from .paths import Layout
from .schema import parse_duration
from .ulid import new_ulid
from .workflow import PARKED

if TYPE_CHECKING:
    from .items import Item

_SUBJECT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._-]{0,79}$")
MAX_REASON = 500
DEFAULT_PARK_AFTER = "24h"


@dataclass(frozen=True)
class Escalation:
    id: str
    subject: str
    reason: str
    opened_by: str
    opened: str
    item: str | None = None
    title: str | None = None
    state: str = "open"  # open | resolved | parked
    note: str | None = None
    closed: str | None = None

    @property
    def is_open(self) -> bool:
        return self.state == "open"

    def label(self) -> str:
        on = f" on {self.item} — {self.title}" if self.item else ""
        return f"{self.id}{on}: {self.reason}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "subject": self.subject,
            "reason": self.reason,
            "item": self.item,
            "title": self.title,
            "opened_by": self.opened_by,
            "opened": self.opened,
            "state": self.state,
            "note": self.note,
            "closed": self.closed,
        }


def fold_escalations(events: Iterable[Mapping[str, Any]]) -> dict[str, Escalation]:
    """Every escalation, by ID, in the order opened."""
    found: dict[str, Escalation] = {}
    for event in events:
        if event.get("type") != "escalation":
            continue
        data = event["data"]
        esc_id = data.get("esc_id")
        if data.get("action") == "opened":
            found[esc_id] = Escalation(
                id=esc_id,
                subject=data["subject"],
                reason=data["reason"],
                opened_by=event["actor"],
                opened=event["ts"],
                item=event.get("item"),
                title=event.get("title"),
            )
        elif esc_id in found and data.get("action") in ("resolved", "parked"):
            found[esc_id] = replace(
                found[esc_id], state=data["action"], note=data.get("note"), closed=event["ts"]
            )
    return found


def open_subject(events: Iterable[Mapping[str, Any]], subject: str) -> Escalation | None:
    """The open escalation with this subject, if any."""
    for esc in fold_escalations(events).values():
        if esc.is_open and esc.subject == subject:
            return esc
    return None


def raise_in(  # noqa: PLR0913, PLR0917 - the escalation's fields, inside a held transaction
    tx: Transaction,
    events: Iterable[Mapping[str, Any]],
    who: Identity,
    subject: str,
    reason: str,
    item: Item | None = None,
) -> Escalation:
    """Open an escalation inside ``tx``, or return the open one with this subject."""
    if not _SUBJECT.match(subject):
        raise ForgeError(
            ExitCode.USAGE,
            "invalid_subject",
            "a subject is 1-80 letters, digits and : . _ - (e.g. go:FEAT-0001)",
        )
    text = reason.strip()
    if not text or len(text) > MAX_REASON or "\n" in text:
        raise ForgeError(
            ExitCode.USAGE, "invalid_reason", f"a reason is one line of 1-{MAX_REASON} characters"
        )
    existing = open_subject(events, subject)
    if existing is not None:
        return existing
    data = {"action": "opened", "esc_id": "esc_" + new_ulid(), "subject": subject, "reason": text}
    event = tx.append(
        "escalation",
        actor=who.role,
        session=who.session,
        data=data,
        item=item.id if item else None,
        title=item.title if item else None,
    )
    return fold_escalations([event])[data["esc_id"]]


def close_in(
    tx: Transaction,
    who: Identity,
    esc: Escalation,
    action: str,
    note: str,
) -> Escalation:
    """Resolve or park ``esc`` inside ``tx``."""
    event = tx.append(
        "escalation",
        actor=who.role,
        session=who.session,
        data={"action": action, "esc_id": esc.id, "note": note},
        item=esc.item,
        title=esc.title,
    )
    return replace(esc, state=action, note=note, closed=event["ts"])


def park_after(config: Mapping[str, Any]) -> timedelta:
    text = (config.get("escalation") or {}).get("park_after") or DEFAULT_PARK_AFTER
    seconds = parse_duration(text)
    return timedelta(seconds=seconds or 0)


@dataclass
class Escalations:
    """Open, resolve and act on escalations as one pinned identity."""

    layout: Layout
    domain: Domain
    identity: Identity | None = None
    config: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        self.store = EventStore(self.layout, self.domain)

    def all(self) -> dict[str, Escalation]:
        return fold_escalations(self.store.events())

    def open_ones(self) -> list[Escalation]:
        return [e for e in self.all().values() if e.is_open]

    def _who(self) -> Identity:
        if self.identity is None:
            raise ForgeError(ExitCode.INTERNAL, "no_identity", "escalations need an identity")
        return self.identity

    def raise_(self, subject: str, reason: str, item_id: str | None = None) -> Escalation:
        """Tell the operator the team is blocked on them. Said once per subject."""
        who = self._who()
        if who.role == OPERATOR:
            raise ForgeError(
                ExitCode.USAGE, "operator_escalation", "the operator does not escalate to itself"
            )
        from .items import fold  # noqa: PLC0415 - items imports this module

        with self.store.transaction() as tx:
            events = list(tx.events())
            item = None
            if item_id is not None:
                item = fold(events, self.domain).get(item_id)
                if item is None:
                    raise ForgeError(ExitCode.NOT_FOUND, "item_not_found", f"no item {item_id}")
            return raise_in(tx, events, who, subject, reason, item)

    def resolve(self, esc_id: str, note: str) -> Escalation:
        """The operator closes an escalation by hand."""
        who = self._who()
        if who.role != OPERATOR:
            raise ForgeError(
                ExitCode.REFUSED,
                "operator_only",
                f"only the operator resolves escalations; this call runs as {who.role}",
            )
        text = note.strip()
        if not text or len(text) > MAX_REASON:
            raise ForgeError(ExitCode.USAGE, "invalid_note", f"a note is 1-{MAX_REASON} characters")
        with self.store.transaction() as tx:
            esc = fold_escalations(tx.events()).get(esc_id)
            if esc is None:
                raise ForgeError(ExitCode.NOT_FOUND, "esc_not_found", f"no escalation {esc_id}")
            if not esc.is_open:
                raise ForgeError(ExitCode.REFUSED, "esc_closed", f"{esc_id} is already {esc.state}")
            return close_in(tx, who, esc, "resolved", text)

    def overdue(self, now: datetime | None = None) -> list[Escalation]:
        """Open escalations on items, unanswered for longer than ``escalation.park_after``."""
        moment = now or datetime.now(UTC)
        limit = park_after(self.config or {})
        return [
            e
            for e in self.open_ones()
            if e.item is not None
            and moment - datetime.fromisoformat(e.opened.replace("Z", "+00:00")) > limit
        ]

    def park_overdue(self, now: datetime | None = None) -> list[Escalation]:
        """Park every item whose escalation went unanswered. Silence is never consent."""
        from .items import Items  # noqa: PLC0415 - items imports this module

        who = self._who()
        items = Items(self.layout, self.domain, who, self.config)
        parked: list[Escalation] = []
        wait = (self.config or {}).get("escalation", {}).get("park_after", DEFAULT_PARK_AFTER)
        for esc in self.overdue(now):
            if esc.item is None:  # pragma: no cover - overdue() keeps only escalations on items
                continue
            item = items.get(esc.item)
            note = f"{esc.id} unanswered for {wait}: {esc.reason}"[:MAX_REASON]
            still_open = items.workflow(item.type).is_open(item.state)
            if not item.archived and still_open and item.state != PARKED:
                items.move(esc.item, PARKED, note=note)
            with self.store.transaction() as tx:
                parked.append(close_in(tx, who, esc, "parked", note))
        return parked
