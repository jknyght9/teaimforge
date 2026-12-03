# SPDX-License-Identifier: Apache-2.0
"""Autonomy: how much the team does without asking.

| Level | The team… |
|---|---|
| ``supervised`` | asks before every workflow move: a move needs the operator's go-ahead |
| ``gated`` | works freely between gates; the operator rules every gate |
| ``delegated`` | gated, plus standing approvals for routine decisions (to come) |
| ``unattended`` | delegated, and wakes on a schedule or a signal (to come) |

The project's level starts as ``config.yaml``'s ``autonomy`` and changes with
``autonomy`` events. An item may be held lower than the project, never higher.
Three rules hold at every level:

- Some decisions never delegate: gates are always the operator's, and desk-only
  gates and item types stay at the desk.
- Lowering is immediate (the operator or the orchestrator); raising is the
  operator's alone, and only at the desk.
- Silence is never consent: a move waiting on a go-ahead is escalated, and an
  escalation left unanswered parks the item (escalations.py).

Moves to ``PARKED`` and the operator's own moves never need a go-ahead.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .domain import OPERATOR, ORCHESTRATOR, Domain
from .errors import ExitCode, ForgeError
from .escalations import close_in, fold_escalations, raise_in
from .events import EventStore, Transaction
from .identity import Identity
from .paths import Layout

if TYPE_CHECKING:
    from .items import Item

LEVELS: tuple[str, ...] = ("supervised", "gated", "delegated", "unattended")
SUPERVISED = "supervised"
INHERIT = "inherit"
MAX_NOTE = 500


def rank(level: str) -> int:
    return LEVELS.index(level)


@dataclass(frozen=True)
class Level:
    """An item's (or the project's) autonomy, and where it comes from."""

    level: str
    project: str
    held: str | None = None  # the item's own, lower level, if any

    def as_dict(self) -> dict[str, Any]:
        return {"level": self.level, "project": self.project, "held": self.held}


def project_level(events: Iterable[Mapping[str, Any]], config: Mapping[str, Any]) -> str:
    """The project's level: the last change, or ``config.yaml``'s ``autonomy``."""
    level = str(config.get("autonomy") or "gated")
    for event in events:
        if event.get("type") == "autonomy" and "item" not in event:
            level = event["data"]["level"]
    return level


def item_holds(events: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Items held below the project, and at what level."""
    held: dict[str, str] = {}
    for event in events:
        if event.get("type") == "autonomy" and "item" in event:
            level = event["data"]["level"]
            if level == INHERIT:
                held.pop(event["item"], None)
            else:
                held[event["item"]] = level
    return held


def level_of(
    events: Iterable[Mapping[str, Any]], config: Mapping[str, Any], item_id: str | None = None
) -> Level:
    """The level that applies: the project's, or the item's if it is held lower."""
    seen = list(events)
    project = project_level(seen, config)
    if item_id is None:
        return Level(project, project)
    held = item_holds(seen).get(item_id)
    if held is None or rank(held) >= rank(project):
        return Level(project, project, held)
    return Level(held, project, held)


def pending_go(events: Iterable[Mapping[str, Any]], item_id: str, target: str) -> str | None:
    """The unspent go-ahead for this move, if any: one given since the item last moved."""
    found: str | None = None
    for event in events:
        if event.get("item") != item_id:
            continue
        if event.get("type") == "state":
            found = None
        elif event.get("type") == "go":
            wanted = event["data"].get("to")
            if wanted in (None, target):
                found = event["id"]
    return found


def require_go(  # noqa: PLR0913, PLR0917 - the move being checked, inside a held transaction
    tx: Transaction,
    events: list[dict[str, Any]],
    config: Mapping[str, Any],
    who: Identity,
    item: Item,
    target: str,
) -> str | None:
    """The go-ahead a move uses; ``None`` if it needs none.

    A supervised move without one is escalated (once) and refused.
    """
    from .workflow import PARKED  # noqa: PLC0415 - workflow imports domain only

    if who.role == OPERATOR or target == PARKED:
        return None
    level = level_of(events, config, item.id)
    if level.level != SUPERVISED:
        return None
    go = pending_go(events, item.id, target)
    if go is not None:
        return go
    esc = raise_in(
        tx,
        events,
        who,
        f"go:{item.id}",
        f"ready to move {item.id} from {item.state} to {target}; waiting on your go-ahead",
        item,
    )
    raise ForgeError(
        ExitCode.REFUSED,
        "needs_go_ahead",
        f"{item.label()} is supervised: {item.state} → {target} needs the operator's "
        f"go-ahead ({esc.id} is waiting on them). Carry on with other work.",
    )


class Autonomy:
    """Change autonomy and give go-aheads, as one pinned identity."""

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
        self.config: Mapping[str, Any] = config or {}
        self.store = EventStore(layout, domain)

    def _who(self) -> Identity:
        if self.identity is None:
            raise ForgeError(ExitCode.INTERNAL, "no_identity", "autonomy writes need an identity")
        return self.identity

    def level(self, item_id: str | None = None) -> Level:
        return level_of(self.store.events(), self.config, item_id)

    def held(self) -> dict[str, str]:
        return item_holds(self.store.events())

    def set(
        self,
        level: str,
        *,
        item_id: str | None = None,
        channel: str = "console",
        note: str | None = None,
    ) -> Level:
        """Change the project's level, or hold an item lower (``inherit`` releases it)."""
        from .gates import LOCAL_CHANNELS, REMOTE_CHANNELS  # noqa: PLC0415 - gates imports items
        from .items import fold  # noqa: PLC0415 - items imports this module

        who = self._who()
        if who.role not in (OPERATOR, ORCHESTRATOR):
            raise ForgeError(
                ExitCode.REFUSED,
                "autonomy_not_yours",
                f"only the operator or the orchestrator changes autonomy; this call runs as "
                f"{who.role}",
            )
        choices = (*LEVELS, INHERIT) if item_id else LEVELS
        if level not in choices:
            raise ForgeError(
                ExitCode.USAGE, "invalid_level", f"autonomy is one of {', '.join(choices)}"
            )
        if channel not in (*LOCAL_CHANNELS, *REMOTE_CHANNELS):
            raise ForgeError(ExitCode.USAGE, "invalid_channel", f"no channel {channel!r}")
        text = note.strip() if note else None
        if text is not None and (not text or len(text) > MAX_NOTE):
            raise ForgeError(ExitCode.USAGE, "invalid_note", f"notes are 1-{MAX_NOTE} characters")
        with self.store.transaction() as tx:
            events = list(tx.events())
            item: Item | None = None
            if item_id is not None:
                item = fold(events, self.domain).get(item_id)
                if item is None:
                    raise ForgeError(ExitCode.NOT_FOUND, "item_not_found", f"no item {item_id}")
            before = level_of(events, self.config, item_id)
            project = before.project
            if item is not None and level not in (INHERIT, project) and rank(level) > rank(project):
                raise ForgeError(
                    ExitCode.USAGE,
                    "above_project",
                    f"an item can be held below the project ({project}), not above it",
                )
            after = project if level == INHERIT else level
            if item is not None:
                after = min(after, project, key=rank)
            raising = rank(after) > rank(before.level)
            if raising and who.role != OPERATOR:
                raise ForgeError(
                    ExitCode.REFUSED,
                    "operator_raises",
                    f"lowering is immediate, but only the operator raises autonomy "
                    f"({before.level} → {after})",
                )
            if raising and channel in REMOTE_CHANNELS:
                raise ForgeError(
                    ExitCode.REFUSED,
                    "desk_only",
                    f"raising autonomy is decided at your desk (tui or console), not from "
                    f"{channel}",
                )
            data: dict[str, Any] = {"level": level, "from": before.level, "channel": channel}
            if text:
                data["note"] = text
            tx.append(
                "autonomy",
                actor=who.role,
                session=who.session,
                data=data,
                item=item.id if item else None,
                title=item.title if item else None,
            )
            if raising and before.level == SUPERVISED:
                self._release_waits(tx, who, events, item_id, after)
        return level_of(self.store.events(), self.config, item_id)

    def _release_waits(
        self,
        tx: Transaction,
        who: Identity,
        events: list[dict[str, Any]],
        item_id: str | None,
        level: str,
    ) -> None:
        """Close go-ahead escalations that no longer apply once autonomy rises."""
        for esc in fold_escalations(events).values():
            if not (esc.is_open and esc.subject.startswith("go:")):
                continue
            if item_id is not None and esc.item != item_id:
                continue
            if item_id is None and esc.item in item_holds(events):
                continue
            close_in(tx, who, esc, "resolved", f"autonomy raised to {level}; no go-ahead needed")

    def go(
        self,
        item_id: str,
        *,
        to: str | None = None,
        channel: str = "console",
        note: str | None = None,
    ) -> dict[str, Any]:
        """The operator lets a supervised item make its next move (to ``to``, or any)."""
        from .gates import LOCAL_CHANNELS, REMOTE_CHANNELS  # noqa: PLC0415 - gates imports items
        from .items import fold  # noqa: PLC0415 - items imports this module

        who = self._who()
        if who.role != OPERATOR:
            raise ForgeError(
                ExitCode.REFUSED,
                "operator_only",
                f"only the operator gives go-aheads; this call runs as {who.role}",
            )
        if channel not in (*LOCAL_CHANNELS, *REMOTE_CHANNELS):
            raise ForgeError(ExitCode.USAGE, "invalid_channel", f"no channel {channel!r}")
        text = note.strip() if note else None
        if text is not None and (not text or len(text) > MAX_NOTE):
            raise ForgeError(ExitCode.USAGE, "invalid_note", f"notes are 1-{MAX_NOTE} characters")
        with self.store.transaction() as tx:
            events = list(tx.events())
            item = fold(events, self.domain).get(item_id)
            if item is None:
                raise ForgeError(ExitCode.NOT_FOUND, "item_not_found", f"no item {item_id}")
            if item.archived:
                raise ForgeError(ExitCode.REFUSED, "item_archived", f"{item.label()} is archived")
            if item.type in self.domain.desk_only_item_types and channel in REMOTE_CHANNELS:
                raise ForgeError(
                    ExitCode.REFUSED,
                    "desk_only",
                    f"{item.type} items are decided at your desk (tui or console), not from "
                    f"{channel}",
                )
            data: dict[str, Any] = {"channel": channel}
            if to:
                data["to"] = to
            if text:
                data["note"] = text
            event = tx.append(
                "go",
                actor=who.role,
                session=who.session,
                data=data,
                item=item.id,
                title=item.title,
            )
            for esc in fold_escalations(events).values():
                if esc.is_open and esc.subject == f"go:{item.id}":
                    close_in(tx, who, esc, "resolved", "go-ahead given")
        return {"go": event["id"], "item": item.id, "title": item.title, "to": to}
