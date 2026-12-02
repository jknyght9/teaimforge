# SPDX-License-Identifier: Apache-2.0
"""Findings, insights, and the item view that shows them."""

from __future__ import annotations

from typing import Any

import pytest

from teaimforge.domain import Domain
from teaimforge.errors import ExitCode, ForgeError
from teaimforge.findings import Findings, check_at, fold_findings, parse_finding_id
from teaimforge.identity import Identity
from teaimforge.insights import Insights, check_tags
from teaimforge.items import Item, Items
from teaimforge.paths import Layout
from teaimforge.views import describe_item

OP = Identity("operator", "console")
VER = Identity("verifier", "s1")
DEV = Identity("developer", "s2")
ORCH = Identity("orchestrator", "s3")


def refused(call: Any) -> ForgeError:
    with pytest.raises(ForgeError) as err:
        call()
    return err.value


@pytest.fixture
def item(layout: Layout, domain: Domain) -> Item:
    return Items(layout, domain, OP).create("widget", "Login form", {})


def findings(layout: Layout, domain: Domain, who: Identity | None) -> Findings:
    return Findings(layout, domain, who)


# --- raising -----------------------------------------------------------------------


def test_findings_are_numbered_per_item(layout: Layout, domain: Domain, item: Item) -> None:
    ver = findings(layout, domain, VER)
    first = ver.add(item.id, "high", "  Password echoed in logs ", at="src/login.py:42")
    second = ver.add(item.id, "low", "Typo", rule="RULE-0007")
    assert (first.id, second.id) == (f"{item.id}:F1", f"{item.id}:F2")
    assert (first.summary, first.source, first.at, first.status()) == (
        "Password echoed in logs",
        "verifier",
        "src/login.py:42",
        "open",
    )
    event = list(ver.store.events())[-1]
    assert (event["type"], event["item"], event["title"]) == ("finding", item.id, "Login form")
    assert event["data"] == {
        "finding_id": second.id,
        "severity": "low",
        "summary": "Typo",
        "source": "verifier",
        "rule": "RULE-0007",
    }
    other = Items(layout, domain, OP).create("widget", "Other", {})
    assert ver.add(other.id, "low", "x").id == f"{other.id}:F1"


@pytest.mark.parametrize(
    ("who", "args", "kwargs", "code", "reason"),
    [
        (
            Identity("orchestrator", "s"),
            ("high", "x"),
            {},
            ExitCode.REFUSED,
            "cannot_raise_findings",
        ),
        (VER, ("severe", "x"), {}, ExitCode.USAGE, "invalid_severity"),
        (VER, ("high", "  "), {}, ExitCode.USAGE, "invalid_summary"),
        (VER, ("high", "x" * 501), {}, ExitCode.USAGE, "invalid_summary"),
        (VER, ("high", "x"), {"rule": "R7"}, ExitCode.USAGE, "invalid_id"),
        (VER, ("high", "x"), {"at": "/etc/passwd:1"}, ExitCode.USAGE, "invalid_at"),
        (VER, ("high", "x"), {"at": "../secret.py:1"}, ExitCode.USAGE, "invalid_at"),
        (VER, ("high", "x"), {"at": "src/a.py:0"}, ExitCode.USAGE, "invalid_at"),
    ],
)
def test_raising_refusals(
    layout: Layout,
    domain: Domain,
    item: Item,
    who: Identity,
    args: tuple[str, str],
    kwargs: dict[str, str],
    code: ExitCode,
    reason: str,
) -> None:
    err = refused(lambda: findings(layout, domain, who).add(item.id, *args, **kwargs))
    assert (err.code, err.reason) == (code, reason)


def test_findings_need_an_open_item(layout: Layout, domain: Domain, item: Item) -> None:
    ver = findings(layout, domain, VER)
    assert refused(lambda: ver.add("WID-0404", "low", "x")).reason == "item_not_found"
    assert refused(lambda: ver.add("bad", "low", "x")).reason == "invalid_id"
    Items(layout, domain, OP).move(item.id, "ABANDONED", note="dropped")
    err = refused(lambda: ver.add(item.id, "low", "x"))
    assert (err.code, err.reason) == (ExitCode.REFUSED, "item_closed")


def test_writes_need_an_identity(layout: Layout, domain: Domain, item: Item) -> None:
    assert refused(lambda: findings(layout, domain, None).add(item.id, "low", "x")).code == (
        ExitCode.INTERNAL
    )
    assert refused(lambda: Insights(layout, domain).add("x")).code == ExitCode.INTERNAL


# --- resolving ---------------------------------------------------------------------


def test_the_source_resolves_its_finding(layout: Layout, domain: Domain, item: Item) -> None:
    ver = findings(layout, domain, VER)
    raised = ver.add(item.id, "high", "Echoed password")
    resolved = ver.resolve(raised.id, "fixed")
    assert resolved.status() == "fixed (verified by verifier)"
    assert ver.all()[raised.id].as_dict()["how"] == "fixed"
    err = refused(lambda: ver.resolve(raised.id, "invalid"))
    assert (err.code, err.reason) == (ExitCode.CONFLICT, "already_resolved")


def test_other_roles_cannot_resolve(layout: Layout, domain: Domain, item: Item) -> None:
    raised = findings(layout, domain, VER).add(item.id, "high", "x")
    err = refused(lambda: findings(layout, domain, DEV).resolve(raised.id, "fixed"))
    assert (err.code, err.reason) == (ExitCode.REFUSED, "not_the_source")
    assert findings(layout, domain, OP).resolve(raised.id, "invalid").status() == (
        "invalid (verified by operator)"
    )


def test_accepting_is_for_the_operator_and_not_for_every_source(
    layout: Layout, domain: Domain, item: Item
) -> None:
    by_dev = findings(layout, domain, DEV).add(item.id, "low", "Style")
    err = refused(lambda: findings(layout, domain, DEV).resolve(by_dev.id, "accepted"))
    assert (err.code, err.reason) == (ExitCode.REFUSED, "operator_only")
    assert findings(layout, domain, OP).resolve(by_dev.id, "accepted").resolution is not None
    by_verifier = findings(layout, domain, VER).add(item.id, "low", "Style")
    err = refused(lambda: findings(layout, domain, OP).resolve(by_verifier.id, "accepted"))
    assert (err.code, err.reason) == (ExitCode.REFUSED, "accept_not_allowed")


@pytest.mark.parametrize(
    ("finding_id", "how", "reason"),
    [
        ("WID-0001:F9", "fixed", "finding_not_found"),
        ("WID-0001-F1", "fixed", "invalid_finding_id"),
        ("WID-0001:F1", "wontfix", "invalid_resolution"),
    ],
)
def test_resolve_refusals(
    layout: Layout, domain: Domain, item: Item, finding_id: str, how: str, reason: str
) -> None:
    findings(layout, domain, VER).add(item.id, "low", "x")
    assert refused(lambda: findings(layout, domain, OP).resolve(finding_id, how)).reason == reason


def test_ids_and_folding() -> None:
    assert parse_finding_id("FEAT-0001:F12") == ("FEAT-0001", 12)
    ts = "2026-11-19T00:00:00.000Z"
    events = [
        {"type": "finding", "item": "WID-0001", "ts": ts, "data": {"finding_id": "WID-0001:F1"}},
        {
            "type": "finding_resolved",
            "ts": ts,
            "data": {"finding_id": "WID-0001:F1", "how": "fixed", "verified_by": "v"},
        },
        {
            "type": "finding_resolved",
            "ts": ts,
            "data": {"finding_id": "WID-0001:F1", "how": "invalid", "verified_by": "v"},
        },
        {
            "type": "finding_resolved",
            "ts": ts,
            "data": {"finding_id": "WID-0009:F1", "how": "fixed"},
        },
    ]
    folded = fold_findings(events)
    assert list(folded) == ["WID-0001:F1"]
    assert folded["WID-0001:F1"].status() == "fixed (verified by v)"


# --- insights -----------------------------------------------------------------------


def test_insights(layout: Layout, domain: Domain, item: Item) -> None:
    insights = Insights(layout, domain, DEV)
    first = insights.add(
        "  Never log request bodies ", from_item=item.id, tags=["Auth", "auth", "logging"]
    )
    assert (first.id, first.summary, first.tags, first.from_item) == (
        "INSIGHT-0001",
        "Never log request bodies",
        ("auth", "logging"),
        item.id,
    )
    second = insights.add("Pin base images by digest")
    assert (second.id, second.from_item, second.label()) == (
        "INSIGHT-0002",
        None,
        "INSIGHT-0002 — Pin base images by digest",
    )
    event = list(insights.store.events())[-2]
    assert (event["item"], event["title"], event["data"]["tags"]) == (
        item.id,
        "Login form",
        ["auth", "logging"],
    )
    assert set(insights.all()) == {"INSIGHT-0001", "INSIGHT-0002"}


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"summary": " "}, "invalid_summary"),
        ({"summary": "x", "tags": ["no spaces"]}, "invalid_tag"),
        ({"summary": "x", "tags": [f"t{i}" for i in range(11)]}, "invalid_tag"),
        ({"summary": "x", "from_item": "WID-0404"}, "item_not_found"),
        ({"summary": "x", "from_item": "nope"}, "invalid_id"),
    ],
)
def test_insight_refusals(
    layout: Layout, domain: Domain, kwargs: dict[str, Any], reason: str
) -> None:
    summary = kwargs.pop("summary")
    assert refused(lambda: Insights(layout, domain, DEV).add(summary, **kwargs)).reason == reason


def test_check_tags_drops_blanks() -> None:
    assert check_tags([" ", "a-b", "A-B"]) == ("a-b",)


# --- the item view -----------------------------------------------------------------


def test_describe_item(layout: Layout, domain: Domain, item: Item) -> None:
    items = Items(layout, domain, OP)
    items.move(item.id, "BUILD", note="go")
    raised = findings(layout, domain, VER).add(item.id, "high", "Echo")
    findings(layout, domain, VER).resolve(raised.id, "fixed")
    Insights(layout, domain, DEV).add("Mask secrets", from_item=item.id)
    view = describe_item(items.store.events(), domain, item.id)
    assert view.item.state == "BUILD"
    assert [f.status() for f in view.findings] == ["fixed (verified by verifier)"]
    assert [x.id for x in view.insights] == ["INSIGHT-0001"]
    (step,) = view.history
    assert (step["from"], step["to"], step["note"], step["actor"]) == (
        "INTAKE",
        "BUILD",
        "go",
        "operator",
    )
    doc = view.as_dict()
    assert doc["findings"][0]["verified_by"] == "verifier"
    assert doc["gates"] == []
    assert refused(lambda: describe_item([], domain, "WID-0404")).reason == "item_not_found"


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"severities": ()}, "severities"),
        ({"severities": ("a", "a")}, "severities"),
        ({"finding_sources": ("ceo",)}, "not domain roles"),
        ({"no_accept_sources": ("developer",), "finding_sources": ()}, "not finding sources"),
    ],
)
def test_domain_finding_rules(domain: Domain, changes: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        Domain(**{**domain.__dict__, **changes})


@pytest.mark.parametrize(
    "at",
    [
        "src/login.py",
        "src/login.py:42",
        "module-2/quiz.md#q3",
        "slides/week1.md#slide-12",
        "videos/lecture-1.mp4@12:05",
        "videos/lecture-1.mp4@1:02:05",
        "node_modules/@types/x.d.ts:7",
    ],
)
def test_at_accepts_places(at: str) -> None:
    assert check_at(at) == at


@pytest.mark.parametrize(
    "at",
    [
        "/etc/passwd",
        "../secret.py",
        "src/../../x.md#a",
        "~/notes.md",
        "a b.md",
        "src//a.py",
        "src/a.py:",
        "src/a.py#",
        "C:\\x.py",
        "C:/x.py",
        "v.mp4@12:65",
        "",
    ],
)
def test_at_refuses(at: str) -> None:
    with pytest.raises(ForgeError) as caught:
        check_at(at)
    assert caught.value.reason == "invalid_at"
