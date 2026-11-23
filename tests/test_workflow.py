# SPDX-License-Identifier: Apache-2.0
"""Workflows: loading, deciding moves, parking, overrides and the generated docs."""

from __future__ import annotations

import itertools
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from pluginforge.config import parse_config
from pluginforge.domain import Domain, ItemType
from pluginforge.errors import ExitCode, ForgeError
from pluginforge.events import EventStore
from pluginforge.identity import Identity
from pluginforge.items import Item, Items, parse_item_file
from pluginforge.paths import Layout
from pluginforge.workflow import (
    ABANDONED,
    BUILTIN_CHECKS,
    PARKED,
    Check,
    CheckContext,
    Condition,
    apply_overrides,
    decide,
    load_workflows,
    to_markdown,
    to_mermaid,
)


@pytest.fixture
def checks(test_checks: dict[str, Any]) -> dict[str, Any]:
    return {**BUILTIN_CHECKS, **test_checks}


OP = Identity("operator", "console")


@pytest.fixture
def items(layout: Layout, domain: Domain) -> Items:
    return Items(layout, domain, OP)


def widget(items: Items, state: str | None = None) -> Item:
    """A new widget, optionally forced into ``state`` by writing the event directly."""
    item = items.create("widget", "W", {})
    if state:
        items.store.append(
            "state",
            actor="operator",
            session="s",
            data={"from": "INTAKE", "to": state},
            item=item.id,
            title="W",
        )
    return items.get(item.id)


def gate(
    items: Items, item_id: str, kind: str, ruling: str | None, n: int = 1, **extra: Any
) -> str:
    gate_id = f"{item_id}:{kind}:{n}"
    items.store.append(
        "gate_opened",
        actor="orchestrator",
        session="s",
        data={"gate": gate_id, "kind": kind, "summary": "x", "options": [], "desk_only": False},
        item=item_id,
        title="W",
    )
    if ruling:
        items.store.append(
            "gate_ruled",
            actor="operator",
            session="s",
            data={"gate": gate_id, "ruling": ruling, "channel": "tui", **extra},
            item=item_id,
            title="W",
        )
    return gate_id


def made(items: Items, item: Item) -> None:
    items.store.append("widget_made", actor="developer", session="s", item=item.id, title="W")


def refused(call: Any) -> ForgeError:
    with pytest.raises(ForgeError) as err:
        call()
    return err.value


# --- loading -----------------------------------------------------------------------


def test_conditions() -> None:
    assert Condition.parse("gate:G1") == Condition("gate", "G1")
    assert str(Condition.parse("made")) == "made"
    with pytest.raises(ValueError, match="not a condition"):
        Condition.parse("Gate:G1")


def test_the_test_workflows_load(domain: Domain) -> None:
    wf = domain.workflows["widget"]
    assert wf.states == ("INTAKE", "BUILD", "REVIEW", "DONE", "ARCHIVED")
    assert wf.targets("INTAKE") == ("BUILD", PARKED, ABANDONED)
    assert wf.targets("DONE") == ()
    assert domain.workflows["gizmo"].targets("NEW") == ("SHIPPED", "HELD", ABANDONED)


GOOD = {"initial": "A", "terminal": ["B"], "transitions": [{"from": "A", "to": "B"}]}


def yaml_for(**changes: Any) -> str:
    import json  # noqa: PLC0415 - local helper

    return json.dumps({"schema": 1, "workflows": {"widget": {**GOOD, **changes}}})


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("schema: 2\nworkflows: {}\n", "unsupported workflow schema"),
        ("schema: 1\nworkflows: {w: {initial: A}}\n", "is required"),
        ("schema: 1\nworkflows: {w: {initial: A, terminal: [], transitions: [], x: 1}}", "x"),
        ("{", "while parsing"),
        (yaml_for(initial="a"), "upper-case"),
        (yaml_for(initial="PARKED"), "cannot be the initial"),
        (yaml_for(transitions=[{"from": "A", "to": "PARKED"}]), "built in"),
        (yaml_for(transitions=[{"from": "PARKED", "to": "B"}]), "only a 'via'"),
        (yaml_for(transitions=[{"from": "ABANDONED", "to": "B"}]), "only a 'via'"),
        (yaml_for(transitions=[{"from": "A", "to": "A"}, {"from": "A", "to": "B"}]), "itself"),
        (yaml_for(transitions=[{"from": "A", "to": "B"}] * 2), "listed twice"),
        (yaml_for(terminal=["C"]), "no transitions into it"),
        (
            yaml_for(transitions=[{"from": "A", "to": "B"}, {"from": "B", "to": "A"}]),
            "'move' transition out",
        ),
        (
            yaml_for(transitions=[{"from": "A", "to": "B"}, {"from": "A", "to": "C"}]),
            "C is not terminal but has no way out",
        ),
        (
            yaml_for(
                terminal=["B", "D"],
                transitions=[{"from": "A", "to": "B"}, {"from": "C", "to": "D"}],
            ),
            "unreachable from A: C",
        ),
        (yaml_for(transitions=[{"from": "A", "to": "B", "requires": ["nope"]}]), "unknown check"),
        (yaml_for(transitions=[{"from": "A", "to": "B", "requires": ["gate"]}]), "gate kind"),
        (yaml_for(transitions=[{"from": "A", "to": "B", "requires": ["made:x"]}]), "no argument"),
        (yaml_for(transitions=[{"from": "A", "to": "B", "requires": ["made", "made"]}]), "twice"),
        (
            yaml_for(transitions=[{"from": "A", "to": "B", "requires": ["field_in:severity"]}]),
            "field=value",
        ),
        (
            yaml_for(transitions=[{"from": "A", "to": "B", "requires": ["gate_revise:G2/Up"]}]),
            "optional target",
        ),
        (
            yaml_for(transitions=[{"from": "A", "to": "B", "requires": ["gate_ruled:G2"]}]),
            "gate kind and ruling",
        ),
    ],
)
def test_bad_workflow_files(text: str, message: str, checks: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=message):
        load_workflows(text, "w.yaml", checks)


def test_field_in_must_name_a_front_matter_field(domain: Domain, checks: dict[str, Any]) -> None:
    text = yaml_for(transitions=[{"from": "A", "to": "B", "requires": ["field_in:colour=red"]}])
    with pytest.raises(ValueError, match="'colour' is not a front-matter field"):
        load_workflows(text, "w.yaml", checks, domain)


def _domain(**kwargs: Any) -> Domain:
    base: dict[str, Any] = {
        "name": "x",
        "title": "X",
        "state_dir": ".x",
        "env_prefix": "X",
        "item_types": (ItemType("widget", "WID", initial_state="A"),),
    }
    return Domain(**{**base, **kwargs})


def test_domain_workflow_rules(checks: dict[str, Any], test_checks: dict[str, Any]) -> None:
    wf = load_workflows(yaml_for(), "w", checks)
    assert _domain(workflows=wf).workflows["widget"].initial == "A"
    with pytest.raises(ValueError, match="exactly one workflow"):
        _domain(workflows=wf, item_types=(ItemType("gadget", "GAD", initial_state="A"),))
    with pytest.raises(ValueError, match="starts at A"):
        _domain(workflows=wf, item_types=(ItemType("widget", "WID"),))
    with pytest.raises(ValueError, match="built-in names"):
        _domain(checks={"gate": test_checks["made"]})
    needs_made = load_workflows(
        yaml_for(transitions=[{"from": "A", "to": "B", "requires": ["made"]}]), "w", checks
    )
    with pytest.raises(ValueError, match="unknown check 'made'"):
        _domain(workflows=needs_made)
    field_check = load_workflows(
        yaml_for(transitions=[{"from": "A", "to": "B", "requires": ["field_in:colour=red"]}]),
        "w",
        checks,
    )
    with pytest.raises(ValueError, match="colour"):
        _domain(workflows=field_check)


# --- moving ------------------------------------------------------------------------


def test_a_widget_walks_its_workflow(items: Items, layout: Layout) -> None:
    item = widget(items)
    moved, old = items.move(item.id, "BUILD")
    assert (moved.state, old) == ("BUILD", "INTAKE")
    err = refused(lambda: items.move(item.id, "REVIEW"))
    assert (err.code, err.reason) == (ExitCode.REFUSED, "condition_unmet")
    assert "widget made (no widget_made event)" in err.detail
    made(items, item)
    items.move(item.id, "REVIEW")
    err = refused(lambda: items.move(item.id, "DONE"))
    assert (err.reason, err.detail.count("no G2 gate")) == ("gate_not_ruled", 1)
    g2 = gate(items, item.id, "G2", "accept")
    items.move(item.id, "DONE", note="ship it")
    last = list(items.store.events())[-1]
    assert last["data"] == {"from": "REVIEW", "to": "DONE", "note": "ship it", "gate": g2}
    front, _ = parse_item_file(items.file(item).read_text(), items.domain, "x")
    assert front["state"] == "DONE"
    assert items.get(item.id).state == "DONE"


def test_a_gate_must_be_ruled_accept_and_is_used_once(items: Items) -> None:
    item = widget(items, "REVIEW")
    gate(items, item.id, "G2", None)
    assert "has not been ruled" in refused(lambda: items.move(item.id, "DONE")).detail
    gate(items, item.id, "G2", "reject", n=2)
    assert "was ruled reject" in refused(lambda: items.move(item.id, "DONE")).detail
    gate(items, item.id, "G2", "revise", n=3, revise_target="implementation")
    items.move(item.id, "BUILD")
    made(items, item)
    items.move(item.id, "REVIEW")
    err = refused(lambda: items.move(item.id, "BUILD"))
    assert "was already used" in err.detail
    assert err.reason == "gate_not_ruled"


def test_revise_needs_the_right_target(items: Items) -> None:
    item = widget(items, "REVIEW")
    gate(items, item.id, "G2", "revise", revise_target="requirements")
    err = refused(lambda: items.move(item.id, "BUILD"))
    assert "was revised to requirements" in err.detail
    gate(items, item.id, "G2", "accept", n=2)
    assert "not revise" in refused(lambda: items.move(item.id, "BUILD")).detail


def test_a_gate_that_was_opened_must_pass(items: Items) -> None:
    item = widget(items, "REVIEW")
    gate(items, item.id, "G2", "accept")
    gate(items, item.id, "CONTAINER", None)
    err = refused(lambda: items.move(item.id, "DONE"))
    assert "CONTAINER passed (if opened)" in err.detail
    assert "has not been ruled" in err.detail
    gate(items, item.id, "CONTAINER", "reject", n=2)
    assert "was ruled reject" in refused(lambda: items.move(item.id, "DONE")).detail
    gate(items, item.id, "CONTAINER", "accept", n=3)
    assert items.move(item.id, "DONE")[0].state == "DONE"


def test_alternatives_and_unavailable_conditions(layout: Layout, domain: Domain) -> None:
    items = Items(layout, domain, OP)
    low = items.create("gizmo", "Low", {"priority": "low"})
    err = refused(lambda: items.move(low.id, "SHIPPED"))
    assert err.reason == "condition_unmet"
    assert "priority high (priority is low); or blessed by the guild" in err.detail
    high = items.create("gizmo", "High", {"priority": "high"})
    assert items.move(high.id, "SHIPPED")[0].state == "SHIPPED"


def test_condition_unavailable_when_nothing_else_could_pass(
    layout: Layout, domain: Domain, workflows_yaml: str, checks: dict[str, Any]
) -> None:
    text = workflows_yaml.replace(
        '      - {from: NEW, to: SHIPPED, requires: ["field_in:priority=high"]}\n', ""
    )
    wfs = load_workflows(text, "t", checks)
    only_pending = Domain(**{**domain.__dict__, "workflows": wfs})
    items = Items(layout, only_pending, OP)
    gizmo = items.create("gizmo", "G", {})
    err = refused(lambda: items.move(gizmo.id, "SHIPPED"))
    assert err.reason == "condition_unavailable"
    assert "not recorded yet" in err.detail


@pytest.mark.parametrize(
    ("state", "target", "code", "reason"),
    [
        ("INTAKE", "DONE", ExitCode.REFUSED, "transition_not_allowed"),
        ("INTAKE", "INTAKE", ExitCode.USAGE, "already_in_state"),
        ("INTAKE", "SHIPPED", ExitCode.USAGE, "unknown_state"),
        ("DONE", "ARCHIVED", ExitCode.REFUSED, "use_command"),
        ("DONE", PARKED, ExitCode.REFUSED, "transition_not_allowed"),
        ("ARCHIVED", "DONE", ExitCode.REFUSED, "transition_not_allowed"),
    ],
)
def test_refusals(items: Items, state: str, target: str, code: ExitCode, reason: str) -> None:
    item = widget(items, None if state == "INTAKE" else state)
    err = refused(lambda: items.move(item.id, target, note="n"))
    assert (err.code, err.reason) == (code, reason)


def test_parking_and_abandoning(items: Items) -> None:
    item = widget(items, "BUILD")
    assert refused(lambda: items.move(item.id, PARKED)).reason == "note_required"
    assert refused(lambda: items.move(item.id, PARKED, note="  ")).reason == "invalid_note"
    items.move(item.id, PARKED, note="waiting on design")
    err = refused(lambda: items.move(item.id, "INTAKE"))
    assert (err.reason, "returns to BUILD" in err.detail) == ("transition_not_allowed", True)
    items.move(item.id, "BUILD")
    items.move(item.id, PARKED, note="again")
    items.move(item.id, ABANDONED, note="dropped")
    assert refused(lambda: items.move(item.id, "BUILD")).reason == "transition_not_allowed"
    assert refused(lambda: items.move(item.id, "ARCHIVED")).reason == "use_command"


def test_a_specific_ruling_and_a_pending_gate(items: Items) -> None:
    gizmo = items.create("gizmo", "G", {})
    err = refused(lambda: items.move(gizmo.id, "HELD"))
    assert (err.reason, "RISK ruled accept" in err.detail) == ("gate_not_ruled", True)
    gate(items, gizmo.id, "RISK", "share", review_by="2030-01-01", party="p", note="n")
    assert "was ruled share, not accept" in refused(lambda: items.move(gizmo.id, "HELD")).detail
    first = gate(items, gizmo.id, "RISK", "accept", n=2, review_by="2030-01-01", note="n")
    items.move(gizmo.id, "HELD")
    assert list(items.store.events())[-1]["data"]["gate"] == first
    err = refused(lambda: items.move(gizmo.id, "NEW"))
    assert "no RISK gate is waiting" in err.detail
    gate(items, gizmo.id, "RISK", None, n=3)
    assert items.move(gizmo.id, "NEW")[0].state == "NEW"


def test_gizmos_cannot_be_parked(layout: Layout, domain: Domain) -> None:
    items = Items(layout, domain, OP)
    gizmo = items.create("gizmo", "G", {})
    assert refused(lambda: items.move(gizmo.id, PARKED, note="n")).reason == (
        "transition_not_allowed"
    )
    err = refused(lambda: items.move(gizmo.id, ABANDONED, note="n"))
    assert (err.reason, "SCRAP accept" in err.detail) == ("gate_not_ruled", True)
    scrap = gate(items, gizmo.id, "SCRAP", "accept")
    assert items.move(gizmo.id, ABANDONED, note="n")[0].state == ABANDONED
    assert list(items.store.events())[-1]["data"]["gate"] == scrap


def test_move_needs_the_item_and_its_file(items: Items) -> None:
    assert refused(lambda: items.move("WID-0404", "BUILD")).reason == "item_not_found"
    assert refused(lambda: items.move("bad", "BUILD")).reason == "invalid_id"
    item = widget(items)
    items.file(item).unlink()
    assert refused(lambda: items.move(item.id, "BUILD")).reason == "item_file_missing"
    assert len([e for e in items.store.events() if e["type"] == "state"]) == 0


def test_no_workflow_for_a_type(layout: Layout, domain: Domain) -> None:
    bare = Domain(**{**domain.__dict__, "workflows": {}})
    items = Items(layout, bare, OP)
    item = items.create("widget", "W", {})
    assert refused(lambda: items.move(item.id, "BUILD")).reason == "no_workflow"


def test_every_unlisted_transition_is_refused(layout: Layout, domain: Domain) -> None:
    """Exhaustive: for each type, from each state to each state."""
    items = Items(layout, domain, OP)
    for type_name, wf in domain.workflows.items():
        states = (*wf.states, PARKED, ABANDONED)
        for source, target in itertools.product(states, states):
            if source in {target, PARKED}:
                continue
            item = items.create(type_name, f"{source} to {target}", {})
            if source != wf.initial:
                items.store.append(
                    "state",
                    actor="operator",
                    session="s",
                    data={"from": wf.initial, "to": source},
                    item=item.id,
                    title=item.title,
                )
            listed = target in wf.targets(source)
            not_listed = {"transition_not_allowed", "use_command"}
            try:
                items.move(item.id, target, note="n")
            except ForgeError as err:
                assert (err.reason in not_listed) == (not listed), (type_name, source, target)
            else:
                assert listed, (type_name, source, target)


# --- overrides ---------------------------------------------------------------------


def config_text(overrides: str) -> str:
    return "schema: 1\nproject: p\nworkflows:\n" + overrides


def test_require_adds_conditions(items: Items, domain: Domain) -> None:
    config = parse_config(
        config_text(
            "  widget:\n    require:\n      - {from: INTAKE, to: BUILD, requires: [made]}\n"
        ),
        domain,
        Path("c.yaml"),
    )
    strict = Items(items.layout, domain, OP, config.data)
    item = widget(strict)
    assert refused(lambda: strict.move(item.id, "BUILD")).reason == "condition_unmet"
    made(items, item)
    assert strict.move(item.id, "BUILD")[0].state == "BUILD"


def test_insert_adds_a_state(items: Items, domain: Domain) -> None:
    config = parse_config(
        config_text(
            "  widget:\n    insert:\n"
            "      - {state: PEER_REVIEW, between: [REVIEW, DONE], requires: ['gate:PEER']}\n"
        ),
        domain,
        Path("c.yaml"),
    )
    strict = Items(items.layout, domain, OP, config.data)
    wf = strict.workflow("widget")
    assert wf.targets("REVIEW") == ("BUILD", "PEER_REVIEW", PARKED, ABANDONED)
    assert [str(c) for c in wf.edges("PEER_REVIEW", "DONE")[0].requires] == [
        "gate:G2",
        "gate_if_opened:CONTAINER",
    ]
    item = widget(strict, "REVIEW")
    assert refused(lambda: strict.move(item.id, "DONE")).reason == "transition_not_allowed"
    gate(strict, item.id, "PEER", "accept")
    strict.move(item.id, "PEER_REVIEW")
    gate(strict, item.id, "G2", "accept")
    assert strict.move(item.id, "DONE")[0].state == "DONE"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ("  sprocket: {}\n", "no workflow for item type"),
        (
            "  widget:\n    require: [{from: INTAKE, to: DONE, requires: [made]}]\n",
            "not a transition",
        ),
        (
            "  widget:\n    require: [{from: DONE, to: ARCHIVED, requires: [made]}]\n",
            "not a transition",
        ),
        (
            "  widget:\n    require: [{from: INTAKE, to: BUILD, requires: [nope]}]\n",
            "unknown check",
        ),
        ("  widget:\n    insert: [{state: X, between: [INTAKE]}]\n", "two states"),
        ("  widget:\n    insert: [{state: BUILD, between: [INTAKE, BUILD]}]\n", "new upper-case"),
        ("  widget:\n    insert: [{state: PARKED, between: [INTAKE, BUILD]}]\n", "new upper-case"),
        ("  widget:\n    insert: [{state: X, between: [INTAKE, DONE]}]\n", "not a transition"),
        (
            "  widget:\n    insert: [{state: X, between: [INTAKE, BUILD], requires: [z]}]\n",
            "unknown",
        ),
        ("  widget:\n    remove: []\n", "unknown key"),
    ],
)
def test_bad_overrides_are_config_errors(domain: Domain, overrides: str, message: str) -> None:
    with pytest.raises(ForgeError) as err:
        parse_config(config_text(overrides), domain, Path("c.yaml"))
    assert err.value.code == ExitCode.DATA
    assert message in err.value.detail


def test_overrides_never_loosen(domain: Domain) -> None:
    """Every path through an overridden workflow keeps every original requirement."""
    base = domain.workflows
    changed = apply_overrides(
        base,
        {"widget": {"insert": [{"state": "QA", "between": ["BUILD", "REVIEW"], "requires": []}]}},
        domain.all_checks,
        domain,
    )["widget"]
    original = {(t.source, t.target): t.requires for t in base["widget"].transitions}
    for t in changed.transitions:
        if (t.source, t.target) in original:
            assert set(original[(t.source, t.target)]) <= set(t.requires)
    assert changed.edges("QA", "REVIEW")[0].requires == original[("BUILD", "REVIEW")]


# --- docs --------------------------------------------------------------------------


def test_mermaid(domain: Domain) -> None:
    assert to_mermaid(domain.workflows["widget"], domain.all_checks) == "\n".join(
        [
            "stateDiagram-v2",
            "    [*] --> INTAKE",
            "    INTAKE --> BUILD",
            "    BUILD --> REVIEW: widget made",
            "    REVIEW --> BUILD: G2 revise (implementation)",
            "    REVIEW --> DONE: G2 accept and CONTAINER passed (if opened)",
            "    DONE --> ARCHIVED: via archive",
            "    ARCHIVED --> [*]",
        ]
    )


def test_markdown(domain: Domain) -> None:
    text = to_markdown(domain.workflows, domain.all_checks, {"widget": "Widget"})
    assert text.startswith("#### Widget\n\n```mermaid\nstateDiagram-v2\n")
    assert "#### gizmo" in text
    assert "This type cannot be parked." in text
    assert "Abandoning needs SCRAP accept." in text
    assert "| NEW | SHIPPED | `field_in:priority=high` — priority high |" in text


def test_checks_see_today(
    items: Items, monkeypatch: pytest.MonkeyPatch, test_checks: dict[str, Any]
) -> None:
    seen: list[date] = []
    original = test_checks["made"].test
    original_label = test_checks["made"].label

    def spy(ctx: Any, arg: str | None) -> Any:
        seen.append(ctx.today)
        return original(ctx, arg)

    monkeypatch.setitem(test_checks, "made", Check(original_label, spy))
    item = widget(items, "BUILD")
    refused(lambda: items.move(item.id, "REVIEW", today=date(2030, 1, 2)))
    assert seen == [date(2030, 1, 2)]


def test_store_is_shared(items: Items) -> None:
    assert isinstance(items.store, EventStore)


def test_gate_ruled_must_name_a_ruling_the_kind_has(domain: Domain, checks: dict[str, Any]) -> None:
    text = yaml_for(transitions=[{"from": "A", "to": "B", "requires": ["gate_ruled:RISK=maybe"]}])
    with pytest.raises(ValueError, match="RISK has no ruling 'maybe'"):
        load_workflows(text, "w.yaml", checks, domain)


def test_decide_via_a_command(domain: Domain) -> None:
    wf = domain.workflows["widget"]
    item = Item("WID-0001", "widget", "W", "DONE", "active/WID-0001/spec.md", "2026-01-01")
    ctx = CheckContext(item=item, events=[], config={}, today=date(2026, 1, 2), domain=domain)
    checks = domain.all_checks
    assert decide(wf, ctx, "DONE", "ARCHIVED", checks=checks, via="archive").allowed
    wrong = decide(wf, ctx, "BUILD", "ARCHIVED", checks=checks, via="archive")
    assert (wrong.allowed, wrong.reason) == (False, "transition_not_allowed")
    assert wrong.detail == "BUILD → ARCHIVED is not made by archive"
    assert [t.source for t in wf.via_edges("archive")] == ["DONE", "ABANDONED"]
