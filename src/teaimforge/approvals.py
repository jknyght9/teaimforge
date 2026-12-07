# SPDX-License-Identifier: Apache-2.0
"""Standing approvals: a decision the operator makes once, for a class of routine ones.

An approval has a name, what it covers, an expiry, and optionally a rate cap:

- ``gate:KIND=RULING`` or ``gate:KIND=RULING@TYPE``: rule gates of one kind one way,
  optionally only on one item type (``gate:G2=accept@chore``).
- ``action:NAME``: an action the team declares (``Domain.actions``), such as
  ``restart-vm``. The core cannot take the action; the team asks first
  (``approval use``), and the core records the use or refuses and escalates.

Granting is the operator's, at the desk; revoking is the operator's, from
anywhere, and immediate. An expiry date is required (at most a year ahead).

An approval is used only for items running at ``delegated`` or ``unattended``
(for an action with no item, the project's level). It never covers a desk-only
gate, a desk-only item type, or a ruling that needs a review date, a party or
a revise target. Every use is an ``approval`` event naming the approval.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from .autonomy import level_of
from .domain import OPERATOR, Domain, GateKind
from .errors import ExitCode, ForgeError
from .escalations import Escalation, raise_in
from .events import EventStore, Transaction
from .identity import Identity
from .paths import Layout

if TYPE_CHECKING:
    from .gates import Gate
    from .items import Item

DELEGATING = ("delegated", "unattended")
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")
_GATE = re.compile(r"^gate:([A-Za-z0-9][A-Za-z0-9_-]*)=([a-z][a-z_-]*)(?:@([a-z][a-z0-9_-]*))?$")
_ACTION = re.compile(r"^action:([a-z0-9][a-z0-9-]*)$")
_CAP = re.compile(r"^([1-9][0-9]{0,3})/(hour|day|week)$")
PERIODS = {"hour": timedelta(hours=1), "day": timedelta(days=1), "week": timedelta(weeks=1)}
MAX_DAYS = 366
MAX_NOTE = 500


@dataclass(frozen=True)
class Cover:
    """What one approval covers."""

    kind: str  # gate | action
    gate_kind: str | None = None
    ruling: str | None = None
    item_type: str | None = None
    action: str | None = None

    def text(self) -> str:
        if self.kind == "action":
            return f"action:{self.action}"
        on = f"@{self.item_type}" if self.item_type else ""
        return f"gate:{self.gate_kind}={self.ruling}{on}"


@dataclass(frozen=True)
class Approval:
    name: str
    cover: Cover
    until: str
    granted: str
    granted_by: str
    cap: str | None = None
    note: str | None = None
    revoked: str | None = None
    uses: tuple[str, ...] = field(default=())

    def active(self, today: date) -> bool:
        return self.revoked is None and date.fromisoformat(self.until) >= today

    def status(self, today: date) -> str:
        if self.revoked:
            return "revoked"
        return "active" if self.active(today) else "expired"

    def under_cap(self, now: datetime) -> bool:
        if self.cap is None:
            return True
        match = _CAP.match(self.cap)
        if match is None:  # pragma: no cover - validated when granted
            return False
        since = now - PERIODS[match.group(2)]
        recent = [u for u in self.uses if _ts(u) > since]
        return len(recent) < int(match.group(1))

    def as_dict(self, today: date | None = None) -> dict[str, Any]:
        return {
            "name": self.name,
            "covers": self.cover.text(),
            "until": self.until,
            "cap": self.cap,
            "note": self.note,
            "granted": self.granted,
            "revoked": self.revoked,
            "uses": len(self.uses),
            "status": self.status(today or datetime.now(UTC).date()),
        }


def _ts(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def parse_cover(domain: Domain, text: str) -> Cover:
    """Parse and check what an approval covers; refuse anything it may never cover."""
    gate = _GATE.match(text)
    if gate:
        kind_name, ruling, item_type = gate.groups()
        kinds = {k.name: k for k in domain.gate_kinds}
        kind: GateKind | None = kinds.get(kind_name)
        if kind is None:
            raise _usage("unknown_gate_kind", f"no gate kind {kind_name}")
        if ruling not in kind.rulings:
            raise _usage("invalid_ruling", f"{kind_name} takes {', '.join(kind.rulings)}")
        if kind_name in domain.desk_only:
            raise _refused(f"{kind_name} gates are desk-only: no approval covers them")
        if ruling in kind.review_required or ruling in kind.party_required:
            raise _refused(f"{kind_name} {ruling} needs a review date or a party: only you rule it")
        if ruling == "revise" and kind.revise_targets:
            raise _refused(f"{kind_name} revise needs a target: only you rule it")
        if item_type is not None:
            if item_type not in {t.name for t in domain.item_types}:
                raise _usage("unknown_item_type", f"no item type {item_type}")
            if item_type in domain.desk_only_item_types:
                raise _refused(f"{item_type} items are desk-only: no approval covers them")
        return Cover("gate", gate_kind=kind_name, ruling=ruling, item_type=item_type)
    action = _ACTION.match(text)
    if action:
        if action.group(1) not in domain.actions:
            known = ", ".join(domain.actions) or "none declared"
            raise _usage("unknown_action", f"no action {action.group(1)} (actions: {known})")
        return Cover("action", action=action.group(1))
    raise _usage(
        "invalid_cover",
        "an approval covers gate:KIND=RULING, gate:KIND=RULING@TYPE or action:NAME",
    )


def _usage(reason: str, detail: str) -> ForgeError:
    return ForgeError(ExitCode.USAGE, reason, detail)


def _refused(detail: str) -> ForgeError:
    return ForgeError(ExitCode.REFUSED, "never_delegated", detail)


def fold_approvals(domain: Domain, events: Iterable[Mapping[str, Any]]) -> dict[str, Approval]:
    """Every approval by name; a name granted again after it ended is the new grant."""
    found: dict[str, Approval] = {}
    for event in events:
        if event.get("type") != "approval":
            continue
        data = event["data"]
        name = data["name"]
        action = data["action"]
        if action == "granted":
            found[name] = Approval(
                name=name,
                cover=parse_cover(domain, data["covers"]),
                until=data["until"],
                granted=event["ts"],
                granted_by=event["actor"],
                cap=data.get("cap"),
                note=data.get("note"),
            )
        elif name in found and action == "revoked":
            found[name] = replace(found[name], revoked=event["ts"])
        elif name in found and action == "used":
            found[name] = replace(found[name], uses=(*found[name].uses, event["ts"]))
    return found


def _usable(approvals: Mapping[str, Approval], name: str, today: date, now: datetime) -> Approval:
    approval = approvals.get(name)
    if approval is None:
        raise ForgeError(ExitCode.NOT_FOUND, "approval_not_found", f"no standing approval {name}")
    if not approval.active(today):
        raise ForgeError(ExitCode.REFUSED, "approval_ended", f"{name} is {approval.status(today)}")
    if not approval.under_cap(now):
        raise ForgeError(
            ExitCode.REFUSED,
            "approval_capped",
            f"{name} has reached its cap ({approval.cap}); the rest go to the operator",
        )
    return approval


def _check_level(
    events: list[dict[str, Any]], config: Mapping[str, Any], item_id: str | None
) -> None:
    level = level_of(events, config, item_id).level
    if level not in DELEGATING:
        where = item_id or "the project"
        raise ForgeError(
            ExitCode.REFUSED,
            "not_delegated",
            f"{where} runs {level}: standing approvals apply only at delegated or unattended",
        )


def use_for_gate(  # noqa: PLR0913, PLR0917 - one ruling's context, inside a held transaction
    tx: Transaction,
    domain: Domain,
    config: Mapping[str, Any],
    events: list[dict[str, Any]],
    who: Identity,
    gate: Gate,
    ruling: str,
    item: Item | None,
    name: str,
) -> Approval:
    """Check that ``name`` covers this ruling, and record its use."""
    now = datetime.now(UTC)
    approval = _usable(fold_approvals(domain, events), name, now.date(), now)
    cover = approval.cover
    if gate.desk_only:
        raise _refused(f"{gate.id} is desk-only: no approval covers it")
    if item is not None and item.type in domain.desk_only_item_types:
        raise _refused(f"{item.type} items are desk-only: no approval covers them")
    fits = (
        cover.kind == "gate"
        and cover.gate_kind == gate.kind
        and cover.ruling == ruling
        and (cover.item_type is None or (item is not None and item.type == cover.item_type))
    )
    if not fits:
        raise ForgeError(
            ExitCode.REFUSED,
            "not_covered",
            f"{name} covers {cover.text()}, not {gate.kind} {ruling} on {gate.item}",
        )
    _check_level(events, config, gate.item)
    tx.append(
        "approval",
        actor=who.role,
        session=who.session,
        data={"action": "used", "name": name, "gate": gate.id, "ruling": ruling},
        item=gate.item,
        title=item.title if item else None,
    )
    return approval


class Approvals:
    """Grant, revoke, list and use standing approvals as one pinned identity."""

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

    def all(self) -> dict[str, Approval]:
        return fold_approvals(self.domain, self.store.events())

    def _who(self) -> Identity:
        if self.identity is None:
            raise ForgeError(ExitCode.INTERNAL, "no_identity", "approvals need an identity")
        return self.identity

    def _operator(self) -> Identity:
        who = self._who()
        if who.role != OPERATOR:
            raise ForgeError(
                ExitCode.REFUSED,
                "operator_only",
                f"only the operator grants and revokes approvals; this call runs as {who.role}",
            )
        return who

    def grant(  # noqa: PLR0913 - the approval's fields
        self,
        name: str,
        covers: str,
        until: str,
        *,
        cap: str | None = None,
        note: str | None = None,
        channel: str = "console",
        today: date | None = None,
    ) -> Approval:
        from .gates import REMOTE_CHANNELS  # noqa: PLC0415 - gates imports this module

        who = self._operator()
        if channel in REMOTE_CHANNELS:
            raise ForgeError(
                ExitCode.REFUSED,
                "desk_only",
                f"standing approvals are granted at your desk (tui or console), not from {channel}",
            )
        if not _NAME.match(name):
            raise _usage("invalid_name", "a name is 2-41 lowercase letters, digits and hyphens")
        cover = parse_cover(self.domain, covers)
        day = today or datetime.now(UTC).date()
        try:
            ends = date.fromisoformat(until)
        except ValueError:
            raise _usage("invalid_until", f"--until {until!r} is not YYYY-MM-DD") from None
        if not day < ends <= day + timedelta(days=MAX_DAYS):
            raise _usage("invalid_until", f"--until is after today and within {MAX_DAYS} days")
        if cap is not None and not _CAP.match(cap):
            raise _usage("invalid_cap", "--max is N/hour, N/day or N/week (N up to 9999)")
        text = note.strip() if note else None
        if text is not None and (not text or len(text) > MAX_NOTE):
            raise _usage("invalid_note", f"notes are 1-{MAX_NOTE} characters")
        with self.store.transaction() as tx:
            events = list(tx.events())
            current = fold_approvals(self.domain, events).get(name)
            if current is not None and current.active(day):
                raise ForgeError(
                    ExitCode.CONFLICT,
                    "approval_exists",
                    f"{name} is already active until {current.until}; revoke it first",
                )
            data: dict[str, Any] = {
                "action": "granted",
                "name": name,
                "covers": cover.text(),
                "until": ends.isoformat(),
                "channel": channel,
            }
            if cap:
                data["cap"] = cap
            if text:
                data["note"] = text
            tx.append("approval", actor=who.role, session=who.session, data=data)
        return self.all()[name]

    def revoke(self, name: str, note: str | None = None, channel: str = "console") -> Approval:
        who = self._operator()
        today = datetime.now(UTC).date()
        with self.store.transaction() as tx:
            approval = fold_approvals(self.domain, tx.events()).get(name)
            if approval is None:
                raise ForgeError(
                    ExitCode.NOT_FOUND, "approval_not_found", f"no standing approval {name}"
                )
            if not approval.active(today):
                raise ForgeError(
                    ExitCode.REFUSED, "approval_ended", f"{name} is {approval.status(today)}"
                )
            data: dict[str, Any] = {"action": "revoked", "name": name, "channel": channel}
            if note and note.strip():
                data["note"] = note.strip()[:MAX_NOTE]
            tx.append("approval", actor=who.role, session=who.session, data=data)
        return self.all()[name]

    def use_action(
        self, action: str, *, item_id: str | None = None, note: str | None = None
    ) -> Approval:
        """Ask before a declared action. Records the use, or refuses and escalates once."""
        from .items import fold  # noqa: PLC0415 - items imports this module

        who = self._who()
        if action not in self.domain.actions:
            known = ", ".join(self.domain.actions) or "none declared"
            raise _usage("unknown_action", f"no action {action} (actions: {known})")
        now = datetime.now(UTC)
        with self.store.transaction() as tx:
            events = list(tx.events())
            item: Item | None = None
            if item_id is not None:
                item = fold(events, self.domain).get(item_id)
                if item is None:
                    raise ForgeError(ExitCode.NOT_FOUND, "item_not_found", f"no item {item_id}")
            approvals = fold_approvals(self.domain, events)
            fitting = [
                a
                for a in approvals.values()
                if a.cover.kind == "action" and a.cover.action == action
            ]
            usable = [a for a in fitting if a.active(now.date()) and a.under_cap(now)]
            level = level_of(events, self.config, item_id).level
            if who.role != OPERATOR and (not usable or level not in DELEGATING):
                why = (
                    f"runs {level}, so approvals do not apply"
                    if usable
                    else "no active standing approval covers it"
                    if not fitting
                    else "its approval has ended or reached its cap"
                )
                esc: Escalation = raise_in(
                    tx,
                    events,
                    who,
                    f"action:{action}:{item_id or 'project'}",
                    f"the team wants to {action}"
                    + (f" for {item_id}" if item_id else "")
                    + f"; {why}",
                    item,
                )
                raise ForgeError(
                    ExitCode.REFUSED,
                    "needs_approval",
                    f"{action}: {why}. Escalated as {esc.id}; do not take the action. "
                    "Carry on with other work.",
                )
            if who.role == OPERATOR and not usable:
                raise ForgeError(
                    ExitCode.USAGE,
                    "operator_needs_none",
                    "the operator acts without approvals; record the action in a note instead",
                )
            approval = usable[0]
            data: dict[str, Any] = {"action": "used", "name": approval.name, "use": action}
            if note and note.strip():
                data["note"] = note.strip()[:MAX_NOTE]
            tx.append(
                "approval",
                actor=who.role,
                session=who.session,
                data=data,
                item=item.id if item else None,
                title=item.title if item else None,
            )
        return self.all()[approval.name]
