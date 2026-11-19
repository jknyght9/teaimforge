# SPDX-License-Identifier: Apache-2.0
"""Messages between roles, relayed by the orchestrator.

No role addresses another directly. The orchestrator records each message it
relays with ``send``, naming the role it came from and the role it goes to.
The domain's rules say which pairs may talk and in which kinds; a project can
remove pairs (``messaging.pairs_remove``) but never add one. A message to a
pair that is not allowed is still recorded, as ``blocked`` with reason
``pair_denied``, so the attempt is on the log.

After ``sent``, a message is ``delivered`` by the orchestrator, then ``acked``
or ``snoozed`` by its recipient. A snoozed message is delivered again once its
``until`` time passes.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from .domain import ORCHESTRATOR, Domain
from .errors import ExitCode, ForgeError
from .events import EventStore
from .identity import Identity
from .paths import Layout
from .ulid import is_ulid, new_ulid

KINDS = ("question", "answer", "finding", "proposal", "handoff")
PRIORITIES = ("urgent", "normal", "low")
STATES = ("delivered", "acked", "snoozed")
MAX_BODY = 8 * 1024  # bytes of UTF-8


@dataclass(frozen=True)
class Message:
    """A message as the log describes it."""

    id: str
    sender: str
    to: str
    kind: str
    priority: str
    body: str
    outcome: str
    sent: str
    state: str = "sent"
    reply_to: str | None = None
    reason: str | None = None
    until: str | None = None

    def label(self) -> str:
        """``msg_… — developer → architect — question``."""
        return f"{self.id} — {self.sender} → {self.to} — {self.kind}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "from": self.sender,
            "to": self.to,
            "kind": self.kind,
            "priority": self.priority,
            "reply_to": self.reply_to,
            "body": self.body,
            "outcome": self.outcome,
            "reason": self.reason,
            "state": self.state,
            "until": self.until,
            "sent": self.sent,
        }


def parse_msg_id(msg_id: str) -> str:
    """The ID itself; USAGE error if it is not ``msg_`` + ULID."""
    if not (msg_id.startswith("msg_") and is_ulid(msg_id[4:])):
        raise ForgeError(ExitCode.USAGE, "invalid_msg_id", f"{msg_id!r} is not a message ID")
    return msg_id


def fold_messages(events: Iterable[Mapping[str, Any]]) -> dict[str, Message]:
    """Every message and its current state, from the log."""
    messages: dict[str, Message] = {}
    for event in events:
        data = event.get("data", {})
        mid = data.get("msg_id")
        if event["type"] == "msg" and isinstance(mid, str):
            messages[mid] = Message(
                id=mid,
                sender=data.get("from", ""),
                to=data.get("to", ""),
                kind=data.get("kind", ""),
                priority=data.get("priority", "normal"),
                body=data.get("body", ""),
                outcome=data.get("outcome", ""),
                sent=event["ts"],
                state="blocked" if data.get("outcome") == "blocked" else "sent",
                reply_to=data.get("reply_to"),
                reason=data.get("reason"),
            )
        elif event["type"] == "msg_state" and mid in messages:
            messages[mid] = replace(
                messages[mid], state=data.get("state", ""), until=data.get("until")
            )
    return messages


def pair_allowed(
    domain: Domain, sender: str, to: str, kind: str, removed: Iterable[str] = ()
) -> bool:
    """Whether the domain's rules let ``sender`` send ``kind`` to ``to``."""
    if sender == to or sender not in domain.roles or to not in domain.roles:
        return False
    if f"{sender}>{to}" in set(removed):
        return False
    return any(rule.allows(sender, to, kind) for rule in domain.message_rules)


def _until(text: str, now: datetime) -> str:
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        raise ForgeError(
            ExitCode.USAGE, "invalid_until", f"--until {text!r} is not an ISO 8601 time"
        ) from None
    if when.tzinfo is None:
        raise ForgeError(
            ExitCode.USAGE, "invalid_until", "--until needs a time zone, e.g. 2026-11-20T09:00Z"
        )
    if when <= now:
        raise ForgeError(ExitCode.USAGE, "invalid_until", "--until must be in the future")
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Messages:
    """Relay messages and record their states as one pinned identity."""

    layout: Layout
    domain: Domain
    identity: Identity | None = None
    config: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        self.store = EventStore(self.layout, self.domain)

    def all(self) -> dict[str, Message]:
        return fold_messages(self.store.events())

    def _who(self) -> Identity:
        if self.identity is None:
            raise ForgeError(ExitCode.INTERNAL, "no_identity", "message writes need an identity")
        return self.identity

    def _removed(self) -> list[str]:
        return list(((self.config or {}).get("messaging") or {}).get("pairs_remove") or [])

    def send(  # noqa: PLR0913 - the message's fields
        self,
        sender: str,
        to: str,
        kind: str,
        body: str,
        *,
        priority: str = "normal",
        reply_to: str | None = None,
    ) -> Message:
        """Write ``msg``. A denied pair is recorded as blocked and then refused (exit 2)."""
        who = self._who()
        if who.role != ORCHESTRATOR:
            raise ForgeError(
                ExitCode.REFUSED,
                "orchestrator_only",
                f"only the orchestrator relays messages; this call runs as {who.role}",
            )
        if sender not in self.domain.roles:
            raise ForgeError(
                ExitCode.USAGE,
                "unknown_role",
                f"--from {sender!r}: messages come from team roles "
                f"({', '.join(self.domain.roles)})",
            )
        if to not in self.domain.all_roles:
            raise ForgeError(ExitCode.USAGE, "unknown_role", f"--to {to!r} is not a role")
        if kind not in KINDS or priority not in PRIORITIES:
            raise ForgeError(
                ExitCode.USAGE,
                "invalid_message",
                f"kind is one of {', '.join(KINDS)}; priority one of {', '.join(PRIORITIES)}",
            )
        text = body.strip()
        if not text or len(text.encode("utf-8")) > MAX_BODY:
            raise ForgeError(
                ExitCode.USAGE,
                "invalid_body",
                f"a body is 1-{MAX_BODY} bytes; put larger content in a file and give its path",
            )
        if reply_to is not None:
            parse_msg_id(reply_to)
        with self.store.transaction() as tx:
            events = list(tx.events())
            if reply_to is not None:
                original = fold_messages(events).get(reply_to)
                if original is None:
                    raise ForgeError(ExitCode.NOT_FOUND, "msg_not_found", f"no message {reply_to}")
                if kind == "answer" and (sender, to) != (original.to, original.sender):
                    raise ForgeError(
                        ExitCode.USAGE,
                        "reply_mismatch",
                        f"an answer to {original.label()} goes from {original.to} "
                        f"to {original.sender}",
                    )
            allowed = pair_allowed(self.domain, sender, to, kind, self._removed())
            msg_id = "msg_" + new_ulid()
            data: dict[str, Any] = {
                "msg_id": msg_id,
                "from": sender,
                "to": to,
                "kind": kind,
                "priority": priority,
                "body": text,
            }
            if reply_to is not None:
                data["reply_to"] = reply_to
            if not allowed:
                data["outcome"] = "blocked"
                data["reason"] = "pair_denied"
            elif kind == "answer" and reply_to is not None:
                data["outcome"] = "answered"
            else:
                data["outcome"] = "relayed"
            event = tx.append("msg", actor=who.role, session=who.session, data=data)
        message = fold_messages([event])[msg_id]
        if not allowed:
            hint = " Use a gate, or ESC, to reach the operator." if to == "operator" else ""
            raise ForgeError(
                ExitCode.REFUSED,
                "pair_denied",
                f"{message.label()} is not an allowed pair; recorded as blocked.{hint}",
            )
        return message

    def set_state(
        self, msg_id: str, state: str, *, until: str | None = None, now: datetime | None = None
    ) -> Message:
        """Write ``msg_state`` (CONTRACT §8.2)."""
        who = self._who()
        parse_msg_id(msg_id)
        if state not in STATES:
            raise ForgeError(
                ExitCode.USAGE, "invalid_state", f"state is one of {', '.join(STATES)}"
            )
        if (until is not None) != (state == "snoozed"):
            raise ForgeError(
                ExitCode.USAGE, "invalid_until", "--until goes with snoozed, and only with it"
            )
        moment = now or datetime.now(UTC)
        with self.store.transaction() as tx:
            message = fold_messages(tx.events()).get(msg_id)
            if message is None:
                raise ForgeError(ExitCode.NOT_FOUND, "msg_not_found", f"no message {msg_id}")
            allowed = {
                ("sent", "delivered"): ORCHESTRATOR,
                ("snoozed", "delivered"): ORCHESTRATOR,
                ("delivered", "acked"): message.to,
                ("delivered", "snoozed"): message.to,
            }
            actor = allowed.get((message.state, state))
            if actor is None:
                raise ForgeError(
                    ExitCode.REFUSED,
                    "invalid_transition",
                    f"{message.label()} is {message.state}; it cannot become {state}",
                )
            if who.role != actor:
                raise ForgeError(
                    ExitCode.REFUSED,
                    "wrong_role",
                    f"{message.label()}: {state} is recorded by {actor}, not {who.role}",
                )
            if message.state == "snoozed" and message.until is not None:
                wake = datetime.fromisoformat(message.until)
                if wake > moment:
                    raise ForgeError(
                        ExitCode.REFUSED,
                        "still_snoozed",
                        f"{message.label()} is snoozed until {message.until}",
                    )
            data: dict[str, Any] = {"msg_id": msg_id, "state": state}
            if until is not None:
                data["until"] = _until(until, moment)
            tx.append("msg_state", actor=who.role, session=who.session, data=data)
        return replace(message, state=state, until=data.get("until"))
