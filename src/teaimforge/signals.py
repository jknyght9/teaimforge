# SPDX-License-Identifier: Apache-2.0
"""Signals: things from outside the team that it should react to, and waking up.

The operator declares in ``config.yaml`` which sources may post which kinds of
signal, and what each becomes::

    signals:
      nightly-ci:
        build_failed: {becomes: item, type: bug}
        flaky_test: {becomes: wake}
      advisories:
        new_cve: {becomes: escalate}
    schedule:
      every: 6h

``item`` opens an item of ``type`` titled with the summary (a repeated ``ref``
while that item is open creates nothing new); ``escalate`` tells the operator;
``wake`` only asks for a run. Undeclared sources and kinds are refused. Posting
is for the ``intake`` role (cron jobs, CI scripts), the orchestrator and the
operator.

The core never runs on its own. ``run due`` says whether an ``unattended`` team
should wake: a signal arrived since the last run started, or ``schedule.every``
has passed since then. A scheduled task or cron does the waking
(``run due && <start the orchestrator>``).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from .autonomy import level_of
from .domain import INTAKE, OPERATOR, ORCHESTRATOR, Domain
from .errors import ExitCode, ForgeError
from .escalations import raise_in
from .events import EventStore
from .identity import Identity
from .paths import Layout
from .runs import fold_runs, open_run
from .schema import parse_duration
from .ulid import new_ulid

_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
MAX_SUMMARY = 200
MAX_REF = 500
POSTERS = (INTAKE, ORCHESTRATOR, OPERATOR)


def _ts(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def pending(events: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Signals posted since the last run started."""
    waiting: list[dict[str, Any]] = []
    for event in events:
        if event.get("type") == "run" and event["data"].get("action") == "start":
            waiting = []
        elif event.get("type") == "signal":
            waiting.append({"ts": event["ts"], **event["data"]})
    return waiting


def due(
    events: Iterable[Mapping[str, Any]], config: Mapping[str, Any], now: datetime | None = None
) -> tuple[bool, str]:
    """Whether an unattended team should wake now, and why (or why not)."""
    seen = list(events)
    moment = now or datetime.now(UTC)
    level = level_of(seen, config).level
    if level != "unattended":
        return False, f"the project runs {level}; only an unattended team wakes itself"
    current = open_run(seen)
    if current is not None:
        return False, f"run {current.id} is already open"
    waiting = pending(seen)
    if waiting:
        last = waiting[-1]
        return True, f"{len(waiting)} signal(s) waiting, the last {last['source']} {last['kind']}"
    every = (config.get("schedule") or {}).get("every")
    if not every:
        return False, "no signals waiting and no schedule set"
    seconds = parse_duration(every) or 0
    runs = list(fold_runs(seen).values())
    if not runs:
        return True, f"no run yet and the schedule is every {every}"
    since = moment - _ts(runs[-1].started)
    if since >= timedelta(seconds=seconds):
        return True, f"the last run started more than {every} ago"
    left = timedelta(seconds=seconds) - since
    return False, f"no signals waiting; next scheduled run in {int(left.total_seconds() // 60)} min"


class Signals:
    """Post signals as one pinned identity."""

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

    def due(self, now: datetime | None = None) -> tuple[bool, str]:
        return due(self.store.events(), self.config, now)

    def post(self, source: str, kind: str, summary: str, ref: str | None = None) -> dict[str, Any]:
        from .items import Items, fold  # noqa: PLC0415 - items imports runs, which this imports

        who = self.identity
        if who is None:
            raise ForgeError(ExitCode.INTERNAL, "no_identity", "signals need an identity")
        if who.role not in POSTERS:
            raise ForgeError(
                ExitCode.REFUSED,
                "intake_only",
                f"signals are posted by intake, the orchestrator or the operator; this call "
                f"runs as {who.role}",
            )
        if not (_NAME.match(source) and _NAME.match(kind)):
            raise ForgeError(
                ExitCode.USAGE, "invalid_signal", "sources and kinds are short lowercase names"
            )
        text = summary.strip()
        if not text or len(text) > MAX_SUMMARY or "\n" in text:
            raise ForgeError(
                ExitCode.USAGE, "invalid_summary", f"a summary is one line of 1-{MAX_SUMMARY}"
            )
        if ref is not None and (not ref or len(ref) > MAX_REF or any(c.isspace() for c in ref)):
            raise ForgeError(
                ExitCode.USAGE, "invalid_ref", f"--ref is 1-{MAX_REF} characters, no spaces"
            )
        rule = ((self.config.get("signals") or {}).get(source) or {}).get(kind)
        if rule is None:
            raise ForgeError(
                ExitCode.REFUSED,
                "undeclared_signal",
                f"{source} {kind} is not declared under signals in config.yaml",
            )
        becomes = rule.get("becomes", "wake")
        data: dict[str, Any] = {
            "sig_id": "sig_" + new_ulid(),
            "source": source,
            "kind": kind,
            "summary": text,
            "becomes": becomes,
        }
        if ref:
            data["ref"] = ref
        events = list(self.store.events())
        if becomes == "item":
            type_name = rule.get("type")
            if type_name not in {t.name for t in self.domain.item_types}:
                raise ForgeError(
                    ExitCode.DATA,
                    "signal_rule_invalid",
                    f"signals.{source}.{kind}: becomes item needs a known type, got {type_name!r}",
                )
            items = fold(events, self.domain)
            earlier = [
                e["data"]["item"]
                for e in events
                if e.get("type") == "signal"
                and ref
                and e["data"].get("source") == source
                and e["data"].get("ref") == ref
                and e["data"].get("item")
            ]
            still_open = [
                i
                for i in earlier
                if i in items and not items[i].archived and _is_open(self, items[i])
            ]
            if still_open:
                data["duplicate_of"] = still_open[-1]
            else:
                made = Items(self.layout, self.domain, who, self.config).create(
                    type_name, text[:120], {}
                )
                data["item"] = made.id
        with self.store.transaction() as tx:
            if becomes == "escalate":
                key = hashlib.sha256(ref.encode()).hexdigest()[:12] if ref else kind
                esc = raise_in(
                    tx, list(tx.events()), who, f"signal:{source}:{key}", f"{source} {kind}: {text}"
                )
                data["escalation"] = esc.id
            tx.append("signal", actor=who.role, session=who.session, data=data)
        return data


def _is_open(signals: Signals, item: Any) -> bool:
    from .workflow import apply_overrides  # noqa: PLC0415 - kept beside its one use

    workflows = apply_overrides(
        signals.domain.workflows,
        signals.config.get("workflows") or {},
        signals.domain.all_checks,
        signals.domain,
    )
    return bool(workflows[item.type].is_open(item.state))
