# SPDX-License-Identifier: Apache-2.0
"""Gates: decisions only the operator can make.

A role opens a gate (``gate_opened``); the operator rules on it once
(``gate_ruled``). A desk-only gate cannot be ruled from a remote channel. Which
gates are desk-only is the domain's baseline plus whatever ``config.yaml``
``notify.desk_only`` adds; a project can add to the list but never remove from
it.

Gate IDs are ``<ITEM-ID>:<KIND>:<n>`` for a gate on an item and ``<KIND>:<n>``
for a project gate, with ``n`` counting from 1 per item and kind.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from .domain import OPERATOR, Domain, GateKind
from .errors import ExitCode, ForgeError
from .events import EventStore
from .identity import Identity
from .items import Item, fold, parse_id, refuse_archived
from .paths import Layout

LOCAL_CHANNELS = ("tui", "console")
REMOTE_CHANNELS = ("claude-app", "slack", "ntfy", "forge")
CHANNELS = LOCAL_CHANNELS + REMOTE_CHANNELS
MAX_SUMMARY = 200
MAX_NOTE = 2000

_GATE_ID = re.compile(r"^(?:([A-Z]+-\d{4,}):)?([A-Z][A-Z0-9_]*):(\d+)$")


@dataclass(frozen=True)
class Gate:
    """A gate as the log describes it."""

    id: str
    kind: str
    item: str | None
    summary: str
    options: tuple[str, ...]
    desk_only: bool
    opened: str  # event timestamp
    ruling: Mapping[str, Any] | None = None

    @property
    def is_open(self) -> bool:
        return self.ruling is None

    def status(self) -> str:
        """``open`` or ``ruled <ruling>``."""
        return "open" if self.ruling is None else f"ruled {self.ruling.get('ruling')}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "item": self.item,
            "summary": self.summary,
            "options": list(self.options),
            "desk_only": self.desk_only,
            "opened": self.opened,
            "status": "open" if self.ruling is None else "ruled",
            "ruling": dict(self.ruling) if self.ruling is not None else None,
        }


def parse_gate_id(gate_id: str) -> tuple[str | None, str, int]:
    """``(item, kind, n)``; USAGE error if malformed."""
    match = _GATE_ID.match(gate_id)
    if not match:
        raise ForgeError(
            ExitCode.USAGE,
            "invalid_gate_id",
            f"{gate_id!r} is not a gate ID like FEAT-0001:G1:1 or CHARTER:1",
        )
    return match.group(1), match.group(2), int(match.group(3))


def fold_gates(events: Iterable[Mapping[str, Any]]) -> dict[str, Gate]:
    """Every gate, from the log. A second ruling on a gate is ignored."""
    gates: dict[str, Gate] = {}
    for event in events:
        data = event.get("data", {})
        if event["type"] == "gate_opened" and "gate" in data:
            gates[data["gate"]] = Gate(
                id=data["gate"],
                kind=data.get("kind", ""),
                item=event.get("item"),
                summary=data.get("summary", ""),
                options=tuple(data.get("options", [])),
                desk_only=bool(data.get("desk_only", True)),
                opened=event["ts"],
            )
        elif event["type"] == "gate_ruled" and data.get("gate") in gates:
            gate = gates[data["gate"]]
            if gate.ruling is None:
                gates[gate.id] = Gate(**{**gate.__dict__, "ruling": dict(data)})
    return gates


def desk_only_entries(domain: Domain, config: Mapping[str, Any]) -> tuple[str, ...]:
    """The domain's baseline plus the project's additions (``KIND`` or ``KIND-severity``)."""
    extra = (config.get("notify") or {}).get("desk_only") or []
    return tuple(dict.fromkeys((*domain.desk_only, *extra)))


def is_desk_only(
    entries: Sequence[str], kind: str, item: Item | None, item_types: Sequence[str] = ()
) -> bool:
    """Whether a gate of ``kind`` on ``item`` must be ruled at the desk.

    Every gate on an item of a type in ``item_types`` is desk-only.
    """
    if kind in entries or (item is not None and item.type in item_types):
        return True
    severity = item.fields.get("severity") if item is not None else None
    return severity is not None and f"{kind}-{severity}" in entries


def _text(value: str | None, name: str, limit: int, *, required: bool) -> str | None:
    if value is None or not value.strip():
        if required:
            raise ForgeError(ExitCode.USAGE, f"{name}_required", f"--{name} is required here")
        return None
    text = value.strip()
    if len(text) > limit:
        raise ForgeError(ExitCode.USAGE, f"invalid_{name}", f"--{name} is 1-{limit} characters")
    return text


@dataclass
class Gates:
    """Open, rule and list gates as one pinned identity."""

    layout: Layout
    domain: Domain
    identity: Identity | None = None
    config: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.store = EventStore(self.layout, self.domain)

    def all(self) -> dict[str, Gate]:
        return fold_gates(self.store.events())

    def get(self, gate_id: str) -> Gate:
        parse_gate_id(gate_id)
        gate = self.all().get(gate_id)
        if gate is None:
            raise ForgeError(ExitCode.NOT_FOUND, "gate_not_found", f"no gate {gate_id}")
        return gate

    def _who(self) -> Identity:
        if self.identity is None:
            raise ForgeError(ExitCode.INTERNAL, "no_identity", "gate writes need an identity")
        return self.identity

    def _kind(self, name: str) -> GateKind:
        for kind in self.domain.gate_kinds:
            if kind.name == name:
                return kind
        known = ", ".join(k.name for k in self.domain.gate_kinds)
        raise ForgeError(ExitCode.USAGE, "unknown_gate_kind", f"{name!r} is not a gate ({known})")

    def open(
        self,
        kind_name: str,
        item_id: str | None,
        summary: str,
        options: Sequence[str] = (),
    ) -> Gate:
        """Write ``gate_opened``. One open gate per item and kind at a time."""
        who = self._who()
        kind = self._kind(kind_name)
        text = _text(summary, "summary", MAX_SUMMARY, required=True)
        if kind.project and item_id is not None:
            raise ForgeError(
                ExitCode.USAGE, "project_gate", f"{kind.name} is a project gate; give no item"
            )
        if not kind.project and item_id is None:
            raise ForgeError(ExitCode.USAGE, "item_required", f"{kind.name} is opened on an item")
        with self.store.transaction() as tx:
            events = list(tx.events())
            item: Item | None = None
            if item_id is not None:
                parse_id(item_id)
                item = fold(events, self.domain).get(item_id)
                if item is None:
                    raise ForgeError(ExitCode.NOT_FOUND, "item_not_found", f"no item {item_id}")
                refuse_archived(item)
                if kind.item_types and item.type not in kind.item_types:
                    raise ForgeError(
                        ExitCode.USAGE,
                        "wrong_item_type",
                        f"{kind.name} is for {', '.join(kind.item_types)} items; "
                        f"{item.label()} is a {item.type}",
                    )
            same = [
                g for g in fold_gates(events).values() if g.kind == kind.name and g.item == item_id
            ]
            still_open = [g for g in same if g.is_open]
            if still_open:
                raise ForgeError(
                    ExitCode.CONFLICT,
                    "gate_already_open",
                    f"{still_open[0].id} is still waiting for a ruling",
                )
            n = len(same) + 1
            gate_id = f"{item_id}:{kind.name}:{n}" if item_id else f"{kind.name}:{n}"
            desk = is_desk_only(
                desk_only_entries(self.domain, self.config),
                kind.name,
                item,
                self.domain.desk_only_item_types,
            )
            clean = [o.strip() for o in options if o.strip()]
            event = tx.append(
                "gate_opened",
                actor=who.role,
                session=who.session,
                data={
                    "gate": gate_id,
                    "kind": kind.name,
                    "summary": text,
                    "options": clean,
                    "desk_only": desk,
                },
                item=item_id,
                title=item.title if item else None,
            )
        return Gate(
            id=gate_id,
            kind=kind.name,
            item=item_id,
            summary=str(text),
            options=tuple(clean),
            desk_only=desk,
            opened=event["ts"],
        )

    def rule(  # noqa: PLR0913 - each argument is one field of the ruling
        self,
        gate_id: str,
        ruling: str,
        *,
        channel: str,
        target: str | None = None,
        note: str | None = None,
        review_by: str | None = None,
        party: str | None = None,
        today: date | None = None,
        under: str | None = None,
    ) -> Gate:
        """Write ``gate_ruled`` (CONTRACT §7.2). Only once.

        The operator rules any gate. A team role may rule one only ``under`` a
        standing approval that covers it (approvals.py), recorded on the ruling.
        """
        who = self._who()
        team = who.role != OPERATOR
        if team and under is None:
            raise ForgeError(
                ExitCode.REFUSED,
                "operator_only",
                f"only the operator rules on gates, or a role under a standing approval "
                f"(--under NAME); this call runs as {who.role}",
            )
        if not team and under is not None:
            raise ForgeError(
                ExitCode.USAGE, "operator_needs_none", "the operator rules without approvals"
            )
        if team:
            channel = "approval"
        elif channel not in CHANNELS:
            raise ForgeError(
                ExitCode.USAGE, "invalid_channel", f"channel is one of {', '.join(CHANNELS)}"
            )
        with self.store.transaction() as tx:
            events = list(tx.events())
            parse_gate_id(gate_id)
            gate = fold_gates(events).get(gate_id)
            if gate is None:
                raise ForgeError(ExitCode.NOT_FOUND, "gate_not_found", f"no gate {gate_id}")
            if not gate.is_open:
                raise ForgeError(
                    ExitCode.CONFLICT,
                    "already_ruled",
                    f"{gate_id} was {gate.status()}; open a new {gate.kind} gate to decide again",
                )
            kind = self._kind(gate.kind)
            if under is not None and note is None and ruling in kind.note_required:
                note = f"under standing approval {under}"
            data = self._ruling(
                kind,
                gate,
                ruling=ruling,
                channel=channel,
                target=target,
                note=note,
                review_by=review_by,
                party=party,
                today=today,
            )
            if under is not None:
                from .approvals import use_for_gate  # noqa: PLC0415 - approvals imports gates

                item = fold(events, self.domain).get(gate.item) if gate.item else None
                use_for_gate(tx, self.domain, self.config, events, who, gate, ruling, item, under)
                data["approval"] = under
            tx.append(
                "gate_ruled",
                actor=who.role,
                session=who.session,
                data=data,
                item=gate.item,
                title=_item_title(events, gate.item, self.domain),
            )
        return Gate(**{**gate.__dict__, "ruling": data})

    def _ruling(  # noqa: PLR0913 - validates one ruling's fields together
        self,
        kind: GateKind,
        gate: Gate,
        *,
        ruling: str,
        channel: str,
        target: str | None,
        note: str | None,
        review_by: str | None,
        party: str | None,
        today: date | None,
    ) -> dict[str, Any]:
        if ruling not in kind.rulings:
            raise ForgeError(
                ExitCode.USAGE,
                "invalid_ruling",
                f"{kind.name} takes {', '.join(kind.rulings)}; got {ruling!r}",
            )
        if gate.desk_only and channel in REMOTE_CHANNELS:
            raise ForgeError(
                ExitCode.REFUSED,
                "desk_only",
                f"{gate.id} must be ruled at your desk (tui or console), not from {channel}",
            )
        if target is not None and not (ruling == "revise" and kind.revise_targets):
            raise ForgeError(
                ExitCode.USAGE, "target_not_allowed", f"{kind.name} {ruling} takes no --target"
            )
        if ruling == "revise" and kind.revise_targets:
            if target is None:
                raise ForgeError(
                    ExitCode.USAGE,
                    "target_required",
                    f"revise on {kind.name} needs --target ({', '.join(kind.revise_targets)})",
                )
            if target not in kind.revise_targets:
                raise ForgeError(
                    ExitCode.USAGE,
                    "invalid_target",
                    f"{kind.name} targets are {', '.join(kind.revise_targets)}",
                )
        text = _text(note, "note", MAX_NOTE, required=ruling in kind.note_required)
        if review_by is not None and ruling not in kind.review_required:
            raise ForgeError(
                ExitCode.USAGE,
                "review_by_not_allowed",
                f"{kind.name} {ruling} takes no --review-by",
            )
        if party is not None and ruling not in kind.party_required:
            raise ForgeError(
                ExitCode.USAGE, "party_not_allowed", f"{kind.name} {ruling} takes no --party"
            )
        who = _text(party, "party", MAX_SUMMARY, required=ruling in kind.party_required)
        data: dict[str, Any] = {"gate": gate.id, "ruling": ruling, "channel": channel}
        if target is not None:
            data["revise_target"] = target
        if text is not None:
            data["note"] = text
        if who is not None:
            data["party"] = who
        if ruling in kind.review_required:
            data["review_by"] = _review_date(review_by, today or datetime.now(UTC).date())
        return data


def _review_date(review_by: str | None, today: date) -> str:
    if review_by is None:
        raise ForgeError(
            ExitCode.USAGE, "review_by_required", "this ruling needs --review-by YYYY-MM-DD"
        )
    try:
        until = date.fromisoformat(review_by)
    except ValueError:
        raise ForgeError(
            ExitCode.USAGE, "invalid_review_by", f"--review-by {review_by!r} is not YYYY-MM-DD"
        ) from None
    if until <= today:
        raise ForgeError(
            ExitCode.USAGE, "invalid_review_by", f"--review-by must be after today ({today})"
        )
    return until.isoformat()


def _item_title(
    events: Iterable[Mapping[str, Any]], item_id: str | None, domain: Domain
) -> str | None:
    if item_id is None:
        return None
    item = fold(events, domain).get(item_id)
    return item.title if item else None
