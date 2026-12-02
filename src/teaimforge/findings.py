# SPDX-License-Identifier: Apache-2.0
"""Findings: problems a reviewing role raises against an item, and their resolution.

A finding is raised by one of the domain's reviewing roles (``finding_sources``)
or the operator, on an open item. It is resolved once, as ``fixed``,
``accepted`` or ``invalid``, by the role that raised it or by the operator.
Only the operator can accept one, and findings from ``no_accept_sources`` can
never be accepted here: the domain manages that risk elsewhere.

Finding IDs are ``<ITEM-ID>:F<n>``, with ``n`` counting from 1 per item.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .domain import OPERATOR, Domain
from .errors import ExitCode, ForgeError
from .events import EventStore
from .identity import Identity
from .items import fold, parse_id
from .paths import Layout
from .walls import enforce_item_write

RESOLUTIONS = ("fixed", "accepted", "invalid")
MAX_SUMMARY = 500

_FINDING_ID = re.compile(r"^([A-Z]+-\d{4,}):F(\d+)$")
_PATH = re.compile(r"^[^\s:#\\~][^\s:#\\]*$")
_LINE = re.compile(r"^(.*):([1-9]\d*)$")
_ANCHOR = re.compile(r"^(.*)#([A-Za-z0-9][A-Za-z0-9._-]{0,63})$")
_TIME = re.compile(r"^(.*)@(?:(\d{1,2}):)?([0-5]?\d):([0-5]\d)$")
_LOOKS_TIMED = re.compile(r"@[\d:]+$")
AT_FORMS = "path, path:line, path#anchor or path@mm:ss"


def check_at(at: str) -> str:
    """Return *at* if it names a place in the product, else refuse.

    The path is relative, has no ``..`` part and no spaces; it may end in a
    line (``:42``), an anchor such as a slide or question (``#q3``) or a time
    in a recording (``@12:05`` or ``@1:02:05``).
    """
    path = "" if _LOOKS_TIMED.search(at) and not _TIME.match(at) else at
    for form in (_TIME, _ANCHOR, _LINE):
        match = form.match(path)
        if match:
            path = match.group(1)
            break
    parts = path.split("/")
    if not _PATH.match(path) or path.startswith("/") or ".." in parts or "" in parts:
        raise ForgeError(
            ExitCode.USAGE,
            "invalid_at",
            f"--at is a relative {AT_FORMS}; got {at!r}",
        )
    return at


@dataclass(frozen=True)
class Finding:
    """A finding as the log describes it."""

    id: str
    item: str
    severity: str
    summary: str
    source: str
    raised: str
    rule: str | None = None
    at: str | None = None
    resolution: Mapping[str, Any] | None = None

    @property
    def is_open(self) -> bool:
        return self.resolution is None

    def status(self) -> str:
        """``open``, or ``fixed (verified by verifier)``."""
        if self.resolution is None:
            return "open"
        return f"{self.resolution['how']} (verified by {self.resolution['verified_by']})"

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "item": self.item,
            "severity": self.severity,
            "summary": self.summary,
            "source": self.source,
            "raised": self.raised,
            "rule": self.rule,
            "at": self.at,
            "status": "open" if self.resolution is None else "resolved",
            "how": self.resolution["how"] if self.resolution else None,
            "verified_by": self.resolution["verified_by"] if self.resolution else None,
        }


def parse_finding_id(finding_id: str) -> tuple[str, int]:
    """``(item, n)``; USAGE error if malformed."""
    match = _FINDING_ID.match(finding_id)
    if not match:
        raise ForgeError(
            ExitCode.USAGE,
            "invalid_finding_id",
            f"{finding_id!r} is not a finding ID like FEAT-0001:F1",
        )
    return match.group(1), int(match.group(2))


def fold_findings(events: Iterable[Mapping[str, Any]]) -> dict[str, Finding]:
    """Every finding, from the log. A second resolution is ignored."""
    found: dict[str, Finding] = {}
    for event in events:
        data = event.get("data", {})
        fid = data.get("finding_id")
        if event["type"] == "finding" and isinstance(fid, str):
            found[fid] = Finding(
                id=fid,
                item=event.get("item", ""),
                severity=data.get("severity", ""),
                summary=data.get("summary", ""),
                source=data.get("source", ""),
                raised=event["ts"],
                rule=data.get("rule"),
                at=data.get("at"),
            )
        elif event["type"] == "finding_resolved" and fid in found:
            current = found[fid]
            if current.resolution is None:
                found[fid] = Finding(**{**current.__dict__, "resolution": dict(data)})
    return found


def _summary(text: str) -> str:
    trimmed = text.strip()
    if not trimmed or len(trimmed) > MAX_SUMMARY:
        raise ForgeError(
            ExitCode.USAGE, "invalid_summary", f"a summary is 1-{MAX_SUMMARY} characters"
        )
    return trimmed


@dataclass
class Findings:
    """Raise and resolve findings as one pinned identity."""

    layout: Layout
    domain: Domain
    identity: Identity | None = None

    def __post_init__(self) -> None:
        self.store = EventStore(self.layout, self.domain)

    def all(self) -> dict[str, Finding]:
        return fold_findings(self.store.events())

    def _who(self) -> Identity:
        if self.identity is None:
            raise ForgeError(ExitCode.INTERNAL, "no_identity", "finding writes need an identity")
        return self.identity

    def add(
        self,
        item_id: str,
        severity: str,
        summary: str,
        *,
        rule: str | None = None,
        at: str | None = None,
    ) -> Finding:
        """Write ``finding`` on an open item."""
        who = self._who()
        if who.role != OPERATOR and who.role not in self.domain.finding_sources:
            raise ForgeError(
                ExitCode.REFUSED,
                "cannot_raise_findings",
                f"{who.role} does not raise findings; "
                f"{', '.join((*self.domain.finding_sources, OPERATOR))} do",
            )
        if severity not in self.domain.severities:
            raise ForgeError(
                ExitCode.USAGE,
                "invalid_severity",
                f"severity is one of {', '.join(self.domain.severities)}",
            )
        text = _summary(summary)
        if rule is not None:
            parse_id(rule)
        if at is not None:
            check_at(at)
        parse_id(item_id)
        with self.store.transaction() as tx:
            events = list(tx.events())
            item = fold(events, self.domain).get(item_id)
            if item is None:
                raise ForgeError(ExitCode.NOT_FOUND, "item_not_found", f"no item {item_id}")
            enforce_item_write(tx, self.domain, who, item.type, item_id)
            workflow = self.domain.workflows.get(item.type)
            if workflow is not None and not workflow.is_open(item.state):
                raise ForgeError(
                    ExitCode.REFUSED,
                    "item_closed",
                    f"{item.label()} is {item.state}; findings go on open items",
                )
            n = 1 + sum(1 for f in fold_findings(events).values() if f.item == item_id)
            finding_id = f"{item_id}:F{n}"
            data: dict[str, Any] = {
                "finding_id": finding_id,
                "severity": severity,
                "summary": text,
                "source": who.role,
            }
            if rule is not None:
                data["rule"] = rule
            if at is not None:
                data["at"] = at
            event = tx.append(
                "finding",
                actor=who.role,
                session=who.session,
                data=data,
                item=item_id,
                title=item.title,
            )
        return Finding(
            id=finding_id,
            item=item_id,
            severity=severity,
            summary=text,
            source=who.role,
            raised=event["ts"],
            rule=rule,
            at=at,
        )

    def resolve(self, finding_id: str, how: str) -> Finding:
        """Write ``finding_resolved``. The raising role or the operator; once."""
        who = self._who()
        if how not in RESOLUTIONS:
            raise ForgeError(
                ExitCode.USAGE, "invalid_resolution", f"--how is one of {', '.join(RESOLUTIONS)}"
            )
        item_id, _ = parse_finding_id(finding_id)
        with self.store.transaction() as tx:
            events = list(tx.events())
            finding = fold_findings(events).get(finding_id)
            if finding is None:
                raise ForgeError(
                    ExitCode.NOT_FOUND, "finding_not_found", f"no finding {finding_id}"
                )
            if not finding.is_open:
                raise ForgeError(
                    ExitCode.CONFLICT,
                    "already_resolved",
                    f"{finding_id} was already resolved: {finding.status()}",
                )
            if who.role not in {finding.source, OPERATOR}:
                raise ForgeError(
                    ExitCode.REFUSED,
                    "not_the_source",
                    f"{finding_id} was raised by {finding.source}; "
                    "only that role or the operator resolves it",
                )
            if how == "accepted" and finding.source in self.domain.no_accept_sources:
                raise ForgeError(
                    ExitCode.REFUSED,
                    "accept_not_allowed",
                    f"findings raised by {finding.source} cannot be accepted here",
                )
            if how == "accepted" and who.role != OPERATOR:
                raise ForgeError(
                    ExitCode.REFUSED, "operator_only", "only the operator accepts a finding"
                )
            item = fold(events, self.domain).get(item_id)
            if item is not None:
                enforce_item_write(tx, self.domain, who, item.type, finding_id)
            data = {"finding_id": finding_id, "how": how, "verified_by": who.role}
            tx.append(
                "finding_resolved",
                actor=who.role,
                session=who.session,
                data=data,
                item=item_id,
                title=item.title if item else None,
            )
        return Finding(**{**finding.__dict__, "resolution": data})
