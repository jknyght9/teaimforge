# SPDX-License-Identifier: Apache-2.0
"""Gates: opening, ruling, desk-only, and their effect on moves."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest

from pluginforge.config import parse_config
from pluginforge.domain import Domain, GateKind
from pluginforge.errors import ExitCode, ForgeError
from pluginforge.gates import Gates, desk_only_entries, fold_gates, is_desk_only, parse_gate_id
from pluginforge.identity import Identity
from pluginforge.items import Items
from pluginforge.paths import Layout

OP = Identity("operator", "console")
ORCH = Identity("orchestrator", "s1")
TODAY = date(2026, 11, 18)


@pytest.fixture
def items(layout: Layout, domain: Domain) -> Items:
    return Items(layout, domain, OP)


@pytest.fixture
def opener(layout: Layout, domain: Domain) -> Gates:
    return Gates(layout, domain, ORCH)


@pytest.fixture
def operator(layout: Layout, domain: Domain) -> Gates:
    return Gates(layout, domain, OP)


def refused(call: Any) -> ForgeError:
    with pytest.raises(ForgeError) as err:
        call()
    return err.value


# --- kinds and IDs -----------------------------------------------------------------


def test_gate_ids() -> None:
    assert parse_gate_id("WID-0001:G2:3") == ("WID-0001", "G2", 3)
    assert parse_gate_id("BUDGET:1") == (None, "BUDGET", 1)
    for bad in ("WID-0001:G2", "g2:1", "WID-1:G2:1", "WID-0001:G2:x"):
        assert refused(lambda b=bad: parse_gate_id(b)).reason == "invalid_gate_id"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"name": "g1", "rulings": ("accept",)}, "upper-case"),
        ({"name": "G1", "rulings": ()}, "lower-case words"),
        ({"name": "G1", "rulings": ("Approve",)}, "lower-case words"),
        ({"name": "G1", "rulings": ("accept",), "note_required": ("maybe",)}, "note_required"),
        ({"name": "G1", "rulings": ("reject",)}, "passing names unknown"),
        ({"name": "G1", "rulings": ("accept",), "party_required": ("x",)}, "party_required"),
        ({"name": "G1", "rulings": ("accept",), "revise_targets": ("spec",)}, "revise targets"),
    ],
)
def test_bad_gate_kinds(kwargs: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        GateKind(**kwargs)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"gate_kinds": (GateKind("A", ("accept",)), GateKind("A", ("accept",)))}, "duplicate"),
        ({"gate_kinds": (GateKind("A", ("accept",), item_types=("nope",)),)}, "unknown item"),
        ({"desk_only": ("NOPE",)}, "desk_only entry 'NOPE'"),
        ({"desk_only": ("RISK-",)}, "desk_only entry 'RISK-'"),
        ({"desk_only_item_types": ("nope",)}, "desk_only_item_types"),
        ({"gate_kinds": (GateKind("G2", ("accept", "revise")),)}, "names no gate kind"),
    ],
)
def test_domain_gate_rules(domain: Domain, changes: dict[str, Any], message: str) -> None:
    fields = {**domain.__dict__, **changes}
    if "desk_only" not in changes:
        fields["desk_only"] = ()
    with pytest.raises(ValueError, match=message):
        Domain(**fields)


def test_config_can_add_desk_only_entries_but_not_unknown_ones(domain: Domain) -> None:
    text = "schema: 1\nproject: p\nnotify:\n  desk_only: [G2, RISK-low]\n"
    config = parse_config(text, domain, Path("c.yaml"))
    entries = desk_only_entries(domain, config.data)
    assert entries == ("BUDGET", "SCRAP", "RISK-high", "G2", "RISK-low")
    with pytest.raises(ForgeError) as err:
        parse_config(text.replace("G2", "G9"), domain, Path("c.yaml"))
    assert (err.value.code, err.value.reason) == (ExitCode.DATA, "config_invalid")
    assert "'G9'" in err.value.detail


def test_desk_only_matches_kind_or_kind_and_severity(items: Items) -> None:
    high = items.create("widget", "H", {"severity": "high"})
    low = items.create("widget", "L", {"severity": "low"})
    entries = ("BUDGET", "RISK-high")
    assert is_desk_only(entries, "BUDGET", None)
    assert is_desk_only(entries, "RISK", high)
    assert not is_desk_only(entries, "RISK", low)
    assert not is_desk_only(entries, "RISK", None)
    assert is_desk_only(entries, "PEER", low, ("widget",))
    assert not is_desk_only(entries, "PEER", low, ("gizmo",))


def test_every_gate_on_a_desk_only_item_type_is_desk_only(layout: Layout, domain: Domain) -> None:
    strict = Domain(**{**domain.__dict__, "desk_only_item_types": ("widget",)})
    item = Items(layout, strict, OP).create("widget", "W", {})
    gate = Gates(layout, strict, ORCH).open("PEER", item.id, "Peer review")
    assert gate.desk_only
    err = refused(lambda: Gates(layout, strict, OP).rule(gate.id, "accept", channel="slack"))
    assert err.reason == "desk_only"


# --- opening -----------------------------------------------------------------------


def test_open_numbers_gates_per_item_and_kind(items: Items, opener: Gates, operator: Gates) -> None:
    item = items.create("widget", "W", {})
    first = opener.open("G2", item.id, "  Ready for review ", ["accept", " ", "revise"])
    assert (first.id, first.summary, first.options, first.desk_only) == (
        f"{item.id}:G2:1",
        "Ready for review",
        ("accept", "revise"),
        False,
    )
    err = refused(lambda: opener.open("G2", item.id, "again"))
    assert (err.code, err.reason) == (ExitCode.CONFLICT, "gate_already_open")
    operator.rule(first.id, "reject", channel="console")
    assert opener.open("G2", item.id, "again").id == f"{item.id}:G2:2"
    assert opener.open("PEER", item.id, "peer").id == f"{item.id}:PEER:1"
    budget = opener.open("BUDGET", None, "Spend more")
    assert (budget.id, budget.item, budget.desk_only) == ("BUDGET:1", None, True)
    event = list(opener.store.events())[-1]
    assert (event["type"], event["actor"], "item" in event) == (
        "gate_opened",
        "orchestrator",
        False,
    )


@pytest.mark.parametrize(
    ("kind", "item", "summary", "code", "reason"),
    [
        ("NOPE", "WID-0001", "s", ExitCode.USAGE, "unknown_gate_kind"),
        ("G2", None, "s", ExitCode.USAGE, "item_required"),
        ("BUDGET", "WID-0001", "s", ExitCode.USAGE, "project_gate"),
        ("G2", "WID-0404", "s", ExitCode.NOT_FOUND, "item_not_found"),
        ("G2", "bad", "s", ExitCode.USAGE, "invalid_id"),
        ("SCRAP", "WID-0001", "s", ExitCode.USAGE, "wrong_item_type"),
        ("G2", "WID-0001", "  ", ExitCode.USAGE, "summary_required"),
        ("G2", "WID-0001", "x" * 201, ExitCode.USAGE, "invalid_summary"),
    ],
)
def test_open_refusals(
    items: Items,
    opener: Gates,
    kind: str,
    item: str | None,
    summary: str,
    code: ExitCode,
    reason: str,
) -> None:
    items.create("widget", "W", {})
    err = refused(lambda: opener.open(kind, item, summary))
    assert (err.code, err.reason) == (code, reason)


def test_writes_need_an_identity(layout: Layout, domain: Domain) -> None:
    err = refused(lambda: Gates(layout, domain).open("BUDGET", None, "s"))
    assert err.code == ExitCode.INTERNAL


# --- ruling ------------------------------------------------------------------------


@pytest.fixture
def g2(items: Items, opener: Gates) -> str:
    item = items.create("widget", "W", {})
    return opener.open("G2", item.id, "Review").id


@pytest.mark.parametrize("role", ["orchestrator", "developer", "verifier"])
def test_only_the_operator_rules(layout: Layout, domain: Domain, g2: str, role: str) -> None:
    err = refused(
        lambda: Gates(layout, domain, Identity(role, "s")).rule(g2, "accept", channel="tui")
    )
    assert (err.code, err.reason) == (ExitCode.REFUSED, "operator_only")


def test_a_gate_is_ruled_once(operator: Gates, g2: str) -> None:
    ruled = operator.rule(g2, "accept", channel="tui", note="  looks good ")
    assert ruled.ruling == {"gate": g2, "ruling": "accept", "channel": "tui", "note": "looks good"}
    assert ruled.status() == "ruled accept"
    err = refused(lambda: operator.rule(g2, "reject", channel="tui"))
    assert (err.code, err.reason) == (ExitCode.CONFLICT, "already_ruled")
    event = list(operator.store.events())[-1]
    assert (event["type"], event["actor"], event["title"]) == ("gate_ruled", "operator", "W")


@pytest.mark.parametrize(
    ("ruling", "kwargs", "reason"),
    [
        ("accept_risk", {}, "invalid_ruling"),
        ("accept", {"party": "vendor"}, "party_not_allowed"),
        ("revise", {}, "target_required"),
        ("revise", {"target": "docs"}, "invalid_target"),
        ("accept", {"target": "spec"}, "target_not_allowed"),
        ("accept", {"review_by": "2027-01-01"}, "review_by_not_allowed"),
        ("accept", {"channel": "pager"}, "invalid_channel"),
        ("accept", {"note": "x" * 2001}, "invalid_note"),
    ],
)
def test_ruling_refusals(
    operator: Gates, g2: str, ruling: str, kwargs: dict[str, Any], reason: str
) -> None:
    args = {"channel": "console", **kwargs}
    err = refused(lambda: operator.rule(g2, ruling, **args))
    assert (err.code, err.reason) == (ExitCode.USAGE, reason)


def test_revise_with_a_target(operator: Gates, g2: str) -> None:
    ruled = operator.rule(g2, "revise", channel="console", target="implementation")
    assert ruled.ruling is not None and ruled.ruling["revise_target"] == "implementation"


def test_revise_on_a_kind_without_targets(items: Items, layout: Layout, domain: Domain) -> None:
    kinds = (*domain.gate_kinds, GateKind("ASK", ("accept", "revise")))
    loose = Domain(**{**domain.__dict__, "gate_kinds": kinds})
    item = Items(layout, loose, OP).create("widget", "W", {})
    gates = Gates(layout, loose, OP)
    gate = gates.open("ASK", item.id, "s")
    err = refused(lambda: gates.rule(gate.id, "revise", channel="console", target="spec"))
    assert err.reason == "target_not_allowed"
    assert gates.rule(gate.id, "revise", channel="console").ruling is not None


@pytest.mark.parametrize("channel", ["claude-app", "slack", "ntfy", "forge"])
def test_desk_only_gates_refuse_remote_channels(
    opener: Gates, operator: Gates, channel: str
) -> None:
    gate = opener.open("BUDGET", None, "Spend more")
    err = refused(lambda: operator.rule(gate.id, "accept", channel=channel))
    assert (err.code, err.reason) == (ExitCode.REFUSED, "desk_only")
    assert operator.rule(gate.id, "accept", channel="tui").ruling is not None


def test_other_gates_accept_remote_channels(operator: Gates, g2: str) -> None:
    assert operator.rule(g2, "accept", channel="ntfy").ruling is not None


def test_rulings_can_need_a_review_date_and_a_party(
    items: Items, opener: Gates, operator: Gates
) -> None:
    item = items.create("widget", "W", {"severity": "high"})
    gate = opener.open("RISK", item.id, "Vendor fix pending")
    assert gate.desk_only
    rule = operator.rule

    def attempt(ruling: str, **kwargs: Any) -> ForgeError:
        return refused(lambda: rule(gate.id, ruling, channel="tui", today=TODAY, **kwargs))

    assert attempt("accept", review_by="2027-01-01").reason == "note_required"
    assert attempt("accept", note="n").reason == "review_by_required"
    assert attempt("accept", note="n", review_by="soon").reason == "invalid_review_by"
    assert attempt("accept", note="n", review_by="2026-11-18").reason == "invalid_review_by"
    assert attempt("share", note="n", review_by="2027-01-01").reason == "party_required"
    ruled = rule(
        gate.id,
        "share",
        channel="tui",
        note="n",
        review_by="2027-01-01",
        party=" Upstream maintainers ",
        today=TODAY,
    )
    assert ruled.ruling is not None
    assert (ruled.ruling["review_by"], ruled.ruling["party"]) == (
        "2027-01-01",
        "Upstream maintainers",
    )


def test_rule_needs_a_real_gate(operator: Gates) -> None:
    assert refused(lambda: operator.rule("WID-0001:G2:9", "accept", channel="tui")).reason == (
        "gate_not_found"
    )
    assert refused(lambda: operator.rule("bad", "accept", channel="tui")).reason == (
        "invalid_gate_id"
    )
    assert refused(lambda: operator.get("BUDGET:4")).reason == "gate_not_found"


# --- gates and moves ---------------------------------------------------------------


def test_a_ruled_gate_lets_the_item_move(items: Items, opener: Gates, operator: Gates) -> None:
    item = items.create("widget", "W", {})
    items.move(item.id, "BUILD")
    items.store.append("widget_made", actor="developer", session="s", item=item.id, title="W")
    items.move(item.id, "REVIEW")
    gate = opener.open("G2", item.id, "Ready")
    assert refused(lambda: items.move(item.id, "DONE")).reason == "gate_not_ruled"
    operator.rule(gate.id, "accept", channel="console")
    moved, _ = items.move(item.id, "DONE")
    assert moved.state == "DONE"
    assert list(items.store.events())[-1]["data"]["gate"] == gate.id


def test_fold_and_list(items: Items, opener: Gates, operator: Gates) -> None:
    item = items.create("widget", "W", {})
    gate = opener.open("G2", item.id, "Ready", ["accept"])
    operator.rule(gate.id, "accept", channel="tui")
    events = list(operator.store.events())
    duplicate = {**events[-1], "data": {**events[-1]["data"], "ruling": "reject"}}
    gates = fold_gates([*events, duplicate])
    assert gates[gate.id].status() == "ruled accept"
    assert operator.get(gate.id).as_dict() == {
        "id": gate.id,
        "kind": "G2",
        "item": item.id,
        "summary": "Ready",
        "options": ["accept"],
        "desk_only": False,
        "opened": gate.opened,
        "status": "ruled",
        "ruling": {"gate": gate.id, "ruling": "accept", "channel": "tui"},
    }
    assert set(operator.all()) == {gate.id}
