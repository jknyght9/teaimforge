# SPDX-License-Identifier: Apache-2.0
"""Runs: one wake-up of the team, with its work plan and its budget.

``run start`` (the orchestrator or the operator) opens a run: it parks items
whose escalations went unanswered, records a ``run`` event, and returns the
work plan — every open item, the level it runs at, where it may move next, and
what it is waiting on. ``run end`` closes the run with its outcome. Starting a
run on a schedule or a signal is done outside the core (a scheduled task, cron).

While a run is open, the lane-guard hook counts every tool call in
``<state>/.run.json``. The first time a run passes ``limits.run_tool_calls`` or
``limits.run_minutes``, or an item's reported tokens pass
``limits.tokens_per_item``, the core records a ``budget`` event and an
escalation, and the hook shows a warning.

``limits.budget_mode`` decides what happens next. ``warn`` (the default): the
work goes on. ``enforce``: a run past its budget refuses every further tool call
from the team's roles (the orchestrator stays free to report and end the run;
the next run starts afresh), and an item past its tokens cannot be moved by the
team until the operator raises the limit or moves it. The operator is never
stopped.
"""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .autonomy import item_holds, level_of
from .domain import OPERATOR, ORCHESTRATOR, Domain
from .errors import ExitCode, ForgeError
from .escalations import Escalation, Escalations, fold_escalations, raise_in
from .events import EventStore, utc_timestamp
from .identity import Identity
from .paths import Layout
from .ulid import new_ulid
from .workflow import apply_overrides

RUN_FILE = ".run.json"
OUTCOMES = ("done", "blocked", "budget", "error")
DEFAULTS = {"run_minutes": 120, "run_tool_calls": 500, "tokens_per_item": 400_000}
MAX_NOTE = 500


@dataclass(frozen=True)
class Run:
    id: str
    started: str
    started_by: str
    level: str
    ended: str | None = None
    outcome: str | None = None
    note: str | None = None

    @property
    def is_open(self) -> bool:
        return self.ended is None

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "started": self.started,
            "started_by": self.started_by,
            "level": self.level,
            "ended": self.ended,
            "outcome": self.outcome,
            "note": self.note,
        }


def fold_runs(events: Iterable[Mapping[str, Any]]) -> dict[str, Run]:
    runs: dict[str, Run] = {}
    for event in events:
        if event.get("type") != "run":
            continue
        data = event["data"]
        if data["action"] == "start":
            runs[data["run_id"]] = Run(
                data["run_id"], event["ts"], event["actor"], data.get("level", "gated")
            )
        elif data["action"] == "end" and data["run_id"] in runs:
            started = runs[data["run_id"]]
            runs[data["run_id"]] = Run(
                started.id,
                started.started,
                started.started_by,
                started.level,
                event["ts"],
                data.get("outcome"),
                data.get("note"),
            )
    return runs


def open_run(events: Iterable[Mapping[str, Any]]) -> Run | None:
    found = [r for r in fold_runs(events).values() if r.is_open]
    return found[-1] if found else None


def enforcing(config: Mapping[str, Any]) -> bool:
    return (config.get("limits") or {}).get("budget_mode") == "enforce"


def item_tokens(events: Iterable[Mapping[str, Any]], item_id: str) -> int:
    return sum(
        int(e["data"].get("tokens", 0))
        for e in events
        if e.get("type") == "budget" and e.get("item") == item_id
    )


def _limit(config: Mapping[str, Any], key: str) -> int:
    return int((config.get("limits") or {}).get(key) or DEFAULTS[key])


def _parse_ts(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


# ------------------------------------------------------------------ the counter


def _counter_path(layout: Layout) -> Path:
    return layout.state / RUN_FILE


def _read_counter(layout: Layout) -> dict[str, Any] | None:
    try:
        return json.loads(_counter_path(layout).read_text(encoding="utf-8"))  # type: ignore[no-any-return]
    except (OSError, ValueError):
        return None


def _write_counter(layout: Layout, counter: Mapping[str, Any]) -> None:
    path = _counter_path(layout)
    tmp = path.with_name(f".{RUN_FILE}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(counter, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


@dataclass(frozen=True)
class Counted:
    """What counting one tool call found: a warning to show, and whether to refuse it."""

    warning: str | None = None
    stop: str | None = None


def count_tool_call(  # noqa: PLR0913, PLR0917 - one hook call's context
    domain: Domain,
    layout: Layout,
    config: Mapping[str, Any],
    role: str | None,
    session: str,
    now: datetime | None = None,
) -> Counted:
    """Count one tool call against the open run.

    The first time a budget is passed, the result carries a warning. Under
    ``limits.budget_mode: enforce`` every call from a team role after that is
    refused (``stop``); the orchestrator and the operator are never refused.
    """
    path = _counter_path(layout)
    if not path.is_file():
        return Counted()
    moment = now or datetime.now(UTC)
    with path.open("r+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            counter = json.loads(handle.read() or "{}")
        except ValueError:
            return Counted()
        counter["calls"] = int(counter.get("calls", 0)) + 1
        by_role = counter.setdefault("by_role", {})
        who = role or ORCHESTRATOR
        by_role[who] = int(by_role.get(who, 0)) + 1
        warned: list[str] = counter.setdefault("warned", [])
        passed: list[tuple[str, int, int]] = []
        calls_limit = _limit(config, "run_tool_calls")
        if counter["calls"] > calls_limit and "tool_calls" not in warned:
            passed.append(("tool_calls", counter["calls"], calls_limit))
        minutes = int((moment - _parse_ts(counter["started"])).total_seconds() // 60)
        minutes_limit = _limit(config, "run_minutes")
        if minutes > minutes_limit and "minutes" not in warned:
            passed.append(("minutes", minutes, minutes_limit))
        warned.extend(kind for kind, _, _ in passed)
        handle.seek(0)
        handle.truncate()
        handle.write(json.dumps(counter, sort_keys=True))
    stop = None
    if enforcing(config) and warned and who not in (ORCHESTRATOR, OPERATOR):
        stop = (
            f"{domain.title}: run {counter['run_id']} is past its budget "
            f"({', '.join(warned)}) and limits.budget_mode is enforce: work has stopped. "
            "The orchestrator can report and end the run; the operator can raise the limit."
        )
    if not passed:
        return Counted(stop=stop)
    action = "stopped" if enforcing(config) else "warned"
    identity = Identity(who, session)
    store = EventStore(layout, domain)
    texts = []
    with store.transaction() as tx:
        events = list(tx.events())
        for kind, used, limit in passed:
            noun = "tool calls" if kind == "tool_calls" else "minutes"
            text = (
                f"run {counter['run_id']} is past its budget: {used} {noun} "
                f"(limits.run_{kind} is {limit})"
            )
            tx.append(
                "budget",
                actor=who,
                session=session,
                data={
                    "run_id": counter["run_id"],
                    "kind": kind,
                    "used": used,
                    "limit": limit,
                    "action": action,
                },
            )
            raise_in(tx, events, identity, f"budget:{counter['run_id']}:{kind}", text)
            texts.append(text)
    after = (
        "Work by the team's roles has stopped (limits.budget_mode is enforce)."
        if enforcing(config)
        else "Work continues; consider ending the run."
    )
    return Counted(f"{domain.title}: " + "; ".join(texts) + ". " + after, stop)


# ------------------------------------------------------------------ the API


@dataclass
class Runs:
    """Start, end and inspect runs as one pinned identity."""

    layout: Layout
    domain: Domain
    identity: Identity | None = None
    config: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        self.store = EventStore(self.layout, self.domain)
        self.cfg: Mapping[str, Any] = self.config or {}

    def _who(self) -> Identity:
        if self.identity is None:
            raise ForgeError(ExitCode.INTERNAL, "no_identity", "runs need an identity")
        who = self.identity
        if who.role not in (ORCHESTRATOR, OPERATOR):
            raise ForgeError(
                ExitCode.REFUSED,
                "orchestrator_only",
                f"only the orchestrator or the operator starts and ends runs; this call runs "
                f"as {who.role}",
            )
        return who

    def current(self) -> Run | None:
        return open_run(self.store.events())

    def start(self, *, replace: bool = False, now: datetime | None = None) -> dict[str, Any]:
        """Open a run: park what went unanswered, then return the work plan."""
        who = self._who()
        moment = now or datetime.now(UTC)
        existing = self.current()
        if existing is not None and not replace:
            raise ForgeError(
                ExitCode.REFUSED,
                "run_open",
                f"run {existing.id} (started {existing.started}) is still open; end it first, "
                "or start with --replace if it was cut off",
            )
        if existing is not None:
            self._end(who, existing, "error", "replaced by a new run (the last one was cut off)")
        parked = Escalations(self.layout, self.domain, who, self.cfg).park_overdue(moment)
        self._escalate_unanswered_urgent(who, moment)
        run_id = "run_" + new_ulid()
        level = level_of(self.store.events(), self.cfg).level
        self.store.append(
            "run",
            actor=who.role,
            session=who.session,
            data={"action": "start", "run_id": run_id, "level": level},
        )
        self._ensure_ignored()
        _write_counter(
            self.layout,
            {
                "run_id": run_id,
                "started": utc_timestamp(moment),
                "calls": 0,
                "by_role": {},
                "warned": [],
            },
        )
        status = self.status(now=moment)
        status["parked"] = [e.as_dict() for e in parked]
        return status

    def _escalate_unanswered_urgent(self, who: Identity, now: datetime) -> None:
        """An urgent message not acknowledged within ``messaging.urgent_escalate_after``
        goes to the operator, once."""
        from .messages import fold_messages  # noqa: PLC0415 - kept beside its one use
        from .schema import parse_duration  # noqa: PLC0415

        wait = (self.cfg.get("messaging") or {}).get("urgent_escalate_after") or "2h"
        limit = parse_duration(wait) or 0
        with self.store.transaction() as tx:
            events = list(tx.events())
            for msg in fold_messages(events).values():
                if msg.priority != "urgent" or msg.state not in ("sent", "delivered"):
                    continue
                if (now - _parse_ts(msg.sent)).total_seconds() < limit:
                    continue
                raise_in(
                    tx,
                    events,
                    who,
                    f"msg:{msg.id}",
                    f"urgent {msg.kind} from {msg.sender} to {msg.to} unanswered for over {wait}",
                )

    def end(self, outcome: str, note: str | None = None) -> Run:
        who = self._who()
        if outcome not in OUTCOMES:
            raise ForgeError(
                ExitCode.USAGE, "invalid_outcome", f"outcome is one of {', '.join(OUTCOMES)}"
            )
        text = note.strip() if note else None
        if text is not None and (not text or len(text) > MAX_NOTE):
            raise ForgeError(ExitCode.USAGE, "invalid_note", f"notes are 1-{MAX_NOTE} characters")
        run = self.current()
        if run is None:
            raise ForgeError(ExitCode.REFUSED, "no_open_run", "no run is open")
        return self._end(who, run, outcome, text)

    def _end(self, who: Identity, run: Run, outcome: str, note: str | None) -> Run:
        counter = _read_counter(self.layout) or {}
        data: dict[str, Any] = {
            "action": "end",
            "run_id": run.id,
            "outcome": outcome,
            "calls": int(counter.get("calls", 0)) if counter.get("run_id") == run.id else 0,
        }
        if note:
            data["note"] = note
        event = self.store.append("run", actor=who.role, session=who.session, data=data)
        _counter_path(self.layout).unlink(missing_ok=True)
        return Run(run.id, run.started, run.started_by, run.level, event["ts"], outcome, note)

    def _ensure_ignored(self) -> None:
        ignore = self.layout.state / ".gitignore"
        try:
            text = ignore.read_text(encoding="utf-8")
        except OSError:
            return
        if RUN_FILE not in text.split():
            ignore.write_text(text + ("" if text.endswith("\n") else "\n") + RUN_FILE + "\n")

    def status(self, now: datetime | None = None) -> dict[str, Any]:
        """The open run (if any), its budget, and the work plan."""
        moment = now or datetime.now(UTC)
        events = list(self.store.events())
        run = open_run(events)
        doc: dict[str, Any] = {"run": run.as_dict() if run else None}
        if run is not None:
            counter = _read_counter(self.layout) or {}
            started = _parse_ts(counter.get("started") or run.started)
            doc["budget"] = {
                "minutes": int((moment - started).total_seconds() // 60),
                "run_minutes": _limit(self.cfg, "run_minutes"),
                "tool_calls": int(counter.get("calls", 0)),
                "run_tool_calls": _limit(self.cfg, "run_tool_calls"),
                "by_role": counter.get("by_role", {}),
                "warned": counter.get("warned", []),
            }
        doc["autonomy"] = level_of(events, self.cfg).as_dict()
        doc["plan"] = plan(self.domain, self.cfg, events)
        doc["waiting"] = [e.as_dict() for e in fold_escalations(events).values() if e.is_open]
        return doc

    def report_tokens(self, item_id: str, tokens: int) -> str | None:
        """Record tokens spent on an item (self-reported, advisory). Returns a warning the
        first time the item passes ``limits.tokens_per_item``."""
        from .items import fold  # noqa: PLC0415 - items imports this module

        who = self.identity
        if who is None:
            raise ForgeError(ExitCode.INTERNAL, "no_identity", "budget reports need an identity")
        if tokens < 1:
            raise ForgeError(ExitCode.USAGE, "invalid_tokens", "--tokens is a positive number")
        limit = _limit(self.cfg, "tokens_per_item")
        with self.store.transaction() as tx:
            events = list(tx.events())
            item = fold(events, self.domain).get(item_id)
            if item is None:
                raise ForgeError(ExitCode.NOT_FOUND, "item_not_found", f"no item {item_id}")
            before = item_tokens(events, item_id)
            run = open_run(events)
            data: dict[str, Any] = {"action": "tokens", "tokens": tokens}
            if run is not None:
                data["run_id"] = run.id
            tx.append(
                "budget",
                actor=who.role,
                session=who.session,
                data=data,
                item=item.id,
                title=item.title,
            )
            total = before + tokens
            if before <= limit < total:
                text = f"{item.id} has used {total} tokens, past limits.tokens_per_item ({limit})"
                raise_in(tx, events, who, f"budget:{item.id}:tokens", text, item)
                if enforcing(self.cfg):
                    return text + ". The team cannot move it until the operator raises the limit."
                return text + ". Work continues."
        return None


def plan(
    domain: Domain, config: Mapping[str, Any], events: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Every open item: its level, where it may go next, and what it is waiting on."""
    from .gates import fold_gates  # noqa: PLC0415 - gates imports items
    from .items import fold  # noqa: PLC0415 - items imports this module

    workflows = apply_overrides(
        domain.workflows, config.get("workflows") or {}, domain.all_checks, domain
    )
    gates = [g for g in fold_gates(events).values() if g.is_open]
    waits: list[Escalation] = [e for e in fold_escalations(events).values() if e.is_open]
    held = item_holds(events)
    rows: list[dict[str, Any]] = []
    for item in fold(events, domain).values():
        workflow = workflows[item.type]
        if item.archived or not workflow.is_open(item.state):
            continue
        waiting = [f"gate {g.id}" for g in gates if g.item == item.id]
        waiting += [f"escalation {e.id}" for e in waits if e.item == item.id]
        rows.append(
            {
                "id": item.id,
                "title": item.title,
                "type": item.type,
                "state": item.state,
                "assignee": item.assignee,
                "autonomy": level_of(events, config, item.id).level,
                "held": held.get(item.id),
                "next": list(workflow.targets(item.state)),
                "waiting": waiting,
            }
        )
    return rows
