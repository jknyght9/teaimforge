# SPDX-License-Identifier: Apache-2.0
"""Autonomy levels, go-aheads, retry limits, escalations, runs and budgets."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from teaimforge.autonomy import Autonomy, level_of, pending_go
from teaimforge.config import load_config
from teaimforge.domain import Domain
from teaimforge.errors import ExitCode, ForgeError
from teaimforge.escalations import Escalations, fold_escalations, park_after
from teaimforge.events import EventStore
from teaimforge.identity import HookDecision, Identity
from teaimforge.items import Items
from teaimforge.paths import Layout
from teaimforge.runs import RUN_FILE, Counted, Runs, count_tool_call, fold_runs
from teaimforge.schema import Field
from teaimforge.walls import lane_guard_hook

OP = Identity("operator", "console")
ORCH = Identity("orchestrator", "s0")
DEV = Identity("developer", "s1")
INTERNAL = ExitCode.INTERNAL


def configure(layout: Layout, domain: Domain, extra: str = "") -> dict[str, Any]:
    if extra:
        text = layout.config.read_text(encoding="utf-8")
        layout.config.write_text(text + extra, encoding="utf-8")
    return dict(load_config(layout, domain).data)


def refused(call: Any) -> ForgeError:
    with pytest.raises(ForgeError) as caught:
        call()
    return caught.value


def events(layout: Layout, domain: Domain, kind: str) -> list[dict[str, Any]]:
    return [e for e in EventStore(layout, domain).events() if e["type"] == kind]


# ------------------------------------------------------------------ levels


def test_the_level_starts_from_config(layout: Layout, domain: Domain) -> None:
    config = configure(layout, domain)
    assert level_of([], config).level == "gated"
    config = configure(layout, domain, "")
    config["autonomy"] = "delegated"
    assert Autonomy(layout, domain, config=config).level().as_dict() == {
        "level": "delegated",
        "project": "delegated",
        "held": None,
    }
    layout.config.write_text(
        layout.config.read_text(encoding="utf-8").replace("autonomy: gated", "autonomy: lax"),
        encoding="utf-8",
    )
    assert refused(lambda: load_config(layout, domain)).reason == "config_invalid"


def test_supervised_moves_need_a_go_ahead(layout: Layout, domain: Domain) -> None:
    config = configure(layout, domain)
    config["autonomy"] = "supervised"
    item = Items(layout, domain, OP, config).create("widget", "W", {})
    dev = Items(layout, domain, DEV, config)
    err = refused(lambda: dev.move(item.id, "BUILD"))
    assert (err.code, err.reason) == (ExitCode.REFUSED, "needs_go_ahead")
    assert "waiting on them" in err.detail
    refused(lambda: dev.move(item.id, "BUILD"))  # asking again says nothing new
    opened = events(layout, domain, "escalation")
    assert len(opened) == 1
    assert opened[0]["data"]["subject"] == f"go:{item.id}"
    assert opened[0]["item"] == item.id
    assert not events(layout, domain, "state")

    autonomy = Autonomy(layout, domain, OP, config)
    autonomy.go(item.id, note="fine")
    assert [e["data"]["action"] for e in events(layout, domain, "escalation")] == [
        "opened",
        "resolved",
    ]
    moved, _ = dev.move(item.id, "BUILD")
    assert moved.state == "BUILD"
    go_id = events(layout, domain, "go")[0]["id"]
    assert events(layout, domain, "state")[-1]["data"]["go"] == go_id
    assert pending_go(EventStore(layout, domain).events(), item.id, "REVIEW") is None
    # the go-ahead is spent: the next move needs another
    assert refused(lambda: dev.move(item.id, "ABANDONED", note="x")).reason == "needs_go_ahead"


def test_a_go_ahead_can_name_the_move(layout: Layout, domain: Domain) -> None:
    config = configure(layout, domain)
    config["autonomy"] = "supervised"
    item = Items(layout, domain, OP, config).create("widget", "W", {})
    Autonomy(layout, domain, OP, config).go(item.id, to="ABANDONED")
    dev = Items(layout, domain, DEV, config)
    assert refused(lambda: dev.move(item.id, "BUILD")).reason == "needs_go_ahead"
    assert dev.move(item.id, "ABANDONED", note="no")[0].state == "ABANDONED"


def test_parking_and_the_operator_need_no_go_ahead(layout: Layout, domain: Domain) -> None:
    config = configure(layout, domain)
    config["autonomy"] = "supervised"
    item = Items(layout, domain, OP, config).create("widget", "W", {})
    Items(layout, domain, DEV, config).move(item.id, "PARKED", note="waiting")
    Items(layout, domain, OP, config).move(item.id, "INTAKE")
    assert not events(layout, domain, "escalation")


def test_only_the_operator_gives_go_aheads(layout: Layout, domain: Domain) -> None:
    config = configure(layout, domain)
    items = Items(layout, domain, OP, config)
    widget = items.create("widget", "W", {})
    gizmo = items.create("gizmo", "G", {})
    err = refused(lambda: Autonomy(layout, domain, ORCH, config).go(widget.id))
    assert err.reason == "operator_only"
    desk = replace(domain, desk_only_item_types=("gizmo",))
    err = refused(lambda: Autonomy(layout, desk, OP, config).go(gizmo.id, channel="slack"))
    assert err.reason == "desk_only"
    err = refused(lambda: Autonomy(layout, domain, OP, config).go("WID-0099"))
    assert err.reason == "item_not_found"
    err = refused(lambda: Autonomy(layout, domain, OP, config).go(widget.id, channel="pigeon"))
    assert err.reason == "invalid_channel"
    err = refused(lambda: Autonomy(layout, domain, OP, config).go(widget.id, note=" "))
    assert err.reason == "invalid_note"
    given = Autonomy(layout, domain, OP, config).go(widget.id, to="BUILD", channel="slack")
    assert given["to"] == "BUILD"
    assert refused(lambda: Autonomy(layout, domain, None, config).go(widget.id)).code == INTERNAL


def test_lowering_is_immediate_and_raising_is_the_operators(layout: Layout, domain: Domain) -> None:
    config = configure(layout, domain)
    orch = Autonomy(layout, domain, ORCH, config)
    assert orch.set("supervised", note="something looks off").level == "supervised"
    err = refused(lambda: orch.set("gated"))
    assert err.reason == "operator_raises"
    op = Autonomy(layout, domain, OP, config)
    assert refused(lambda: op.set("gated", channel="slack")).reason == "desk_only"
    assert op.set("supervised", channel="slack").level == "supervised"  # not a raise
    assert op.set("unattended").level == "unattended"
    changes = events(layout, domain, "autonomy")
    assert [(e["data"]["from"], e["data"]["level"]) for e in changes] == [
        ("gated", "supervised"),
        ("supervised", "supervised"),
        ("supervised", "unattended"),
    ]
    dev = Autonomy(layout, domain, DEV, config)
    assert refused(lambda: dev.set("supervised")).reason == "autonomy_not_yours"
    assert refused(lambda: op.set("free")).reason == "invalid_level"
    assert refused(lambda: op.set("inherit")).reason == "invalid_level"
    assert refused(lambda: op.set("gated", channel="pigeon")).reason == "invalid_channel"
    assert refused(lambda: op.set("gated", note=" ")).reason == "invalid_note"
    assert refused(lambda: Autonomy(layout, domain, None, config).set("gated")).code == INTERNAL


def test_an_item_can_be_held_lower(layout: Layout, domain: Domain) -> None:
    config = configure(layout, domain)
    item = Items(layout, domain, OP, config).create("widget", "W", {})
    orch = Autonomy(layout, domain, ORCH, config)
    held = orch.set("supervised", item_id=item.id)
    assert held.as_dict() == {"level": "supervised", "project": "gated", "held": "supervised"}
    assert orch.held() == {item.id: "supervised"}
    op = Autonomy(layout, domain, OP, config)
    assert refused(lambda: op.set("unattended", item_id=item.id)).reason == "above_project"
    assert refused(lambda: orch.set("inherit", item_id=item.id)).reason == "operator_raises"
    assert refused(lambda: op.set("gated", item_id="WID-0099")).reason == "item_not_found"
    # the project dropping below a hold leaves the item at the project's level
    op.set("supervised")
    assert op.level(item.id).level == "supervised"
    op.set("gated")
    assert op.set("inherit", item_id=item.id).as_dict() == {
        "level": "gated",
        "project": "gated",
        "held": None,
    }
    assert op.held() == {}


def test_raising_releases_go_ahead_waits(layout: Layout, domain: Domain) -> None:
    config = configure(layout, domain)
    items = Items(layout, domain, OP, config)
    first = items.create("widget", "A", {})
    second = items.create("widget", "B", {})
    op = Autonomy(layout, domain, OP, config)
    op.set("supervised")
    op.set("supervised", item_id=second.id)
    dev = Items(layout, domain, DEV, config)
    refused(lambda: dev.move(first.id, "BUILD"))
    refused(lambda: dev.move(second.id, "BUILD"))
    op.set("gated")
    waits = fold_escalations(EventStore(layout, domain).events())
    assert {e.item: e.state for e in waits.values()} == {
        first.id: "resolved",
        second.id: "open",  # still held at supervised
    }
    assert dev.move(first.id, "BUILD")[0].state == "BUILD"
    op.set("inherit", item_id=second.id)
    waits = fold_escalations(EventStore(layout, domain).events())
    assert all(e.state == "resolved" for e in waits.values())


# ------------------------------------------------------------------ retry limits


def test_entry_limits_refuse_and_escalate(layout: Layout, domain: Domain) -> None:
    limited = replace(
        domain,
        limits={"build_attempts": Field("int", default=5, minimum=1)},
        entry_limits={"BUILD": "build_attempts"},
    )
    config = configure(layout, limited, "limits:\n  build_attempts: 2\n")
    item = Items(layout, limited, OP, config).create("widget", "W", {})
    dev = Items(layout, limited, DEV, config)
    dev.move(item.id, "BUILD")
    dev.move(item.id, "PARKED", note="pause")
    dev.move(item.id, "BUILD")
    dev.move(item.id, "PARKED", note="pause")
    err = refused(lambda: dev.move(item.id, "BUILD"))
    assert (err.code, err.reason) == (ExitCode.REFUSED, "limit_reached")
    assert "limits.build_attempts" in err.detail
    [esc] = fold_escalations(EventStore(layout, limited).events()).values()
    assert esc.subject == f"limit:{item.id}:BUILD"
    assert Items(layout, limited, OP, config).move(item.id, "BUILD")[0].state == "BUILD"


def test_entry_limits_are_checked(domain: Domain) -> None:
    tries = {"tries": Field("int", default=3, minimum=1)}
    with pytest.raises(ValueError, match="not a workflow state"):
        replace(domain, limits=tries, entry_limits={"NOWHERE": "tries"})
    with pytest.raises(ValueError, match="not one of the team's limits"):
        replace(domain, limits=tries, entry_limits={"BUILD": "patience"})
    with pytest.raises(ValueError, match="are the core's"):
        replace(domain, limits={"run_minutes": Field("int", default=1)})
    with pytest.raises(ValueError, match="must be an int with a default"):
        replace(domain, limits={"tries": Field("str", default="x")})
    with pytest.raises(ValueError, match="lowercase words"):
        replace(domain, limits={"Tries": Field("int", default=1)})
    with pytest.raises(ValueError, match="the core's or not a plain name"):
        replace(domain, channels=("slack",))
    assert replace(domain, channels=("forge",)).remote_channels[-1] == "forge"


def test_a_teams_limits_join_the_core_section(layout: Layout, domain: Domain) -> None:
    team = replace(domain, limits={"tries": Field("int", default=3, minimum=1)})
    assert configure(layout, team)["limits"]["tries"] == 3
    assert configure(layout, team, "limits:\n  tries: 7\n")["limits"]["tries"] == 7
    assert refused(lambda: configure(layout, domain)).reason == "config_unknown_key"


# ------------------------------------------------------------------ escalations


def test_escalations_are_said_once_and_closed_by_the_operator(
    layout: Layout, domain: Domain
) -> None:
    config = configure(layout, domain)
    item = Items(layout, domain, OP, config).create("widget", "W", {})
    team = Escalations(layout, domain, DEV, config)
    first = team.raise_("dep:" + item.id, "needs a new dependency approved", item.id)
    again = team.raise_("dep:" + item.id, "said differently")
    assert again.id == first.id
    assert first.label() == f"{first.id} on {item.id} — W: needs a new dependency approved"
    plain = team.raise_("sched", "no schedule set")
    assert plain.label() == f"{plain.id}: no schedule set"
    assert [e.id for e in team.open_ones()] == [first.id, plain.id]
    assert refused(lambda: team.resolve(first.id, "ok")).reason == "operator_only"
    op = Escalations(layout, domain, OP, config)
    assert refused(lambda: op.raise_("x", "y")).reason == "operator_escalation"
    done = op.resolve(first.id, "approved")
    assert (done.state, done.note) == ("resolved", "approved")
    assert refused(lambda: op.resolve(first.id, "again")).reason == "esc_closed"
    assert refused(lambda: op.resolve("esc_nope", "x")).reason == "esc_not_found"
    assert refused(lambda: op.resolve(plain.id, " ")).reason == "invalid_note"
    assert refused(lambda: team.raise_("bad subject", "x")).reason == "invalid_subject"
    assert refused(lambda: team.raise_("ok", "")).reason == "invalid_reason"
    assert refused(lambda: team.raise_("ok", "x", "WID-0099")).reason == "item_not_found"
    nobody = Escalations(layout, domain, None, config)
    assert refused(lambda: nobody.raise_("a", "b")).code == INTERNAL
    assert team.raise_("dep:" + item.id, "asked again").id != first.id  # closed, so new


def test_silence_parks_never_approves(layout: Layout, domain: Domain) -> None:
    config = configure(layout, domain, "escalation:\n  park_after: 2h\n")
    assert park_after(config) == timedelta(hours=2)
    items = Items(layout, domain, OP, config)
    waiting = items.create("widget", "Waiting", {})
    finished = items.create("widget", "Finished", {})
    team = Escalations(layout, domain, DEV, config)
    team.raise_("q:a", "which colour?", waiting.id)
    team.raise_("q:b", "ship it?", finished.id)
    team.raise_("q:c", "no item")
    Items(layout, domain, DEV, config).move(finished.id, "ABANDONED", note="dropped")
    later = datetime.now(UTC) + timedelta(hours=3)
    assert len(team.overdue(datetime.now(UTC))) == 0
    assert {e.item for e in team.overdue(later)} == {waiting.id, finished.id}
    parked = Escalations(layout, domain, ORCH, config).park_overdue(later)
    assert {e.state for e in parked} == {"parked"}
    assert Items(layout, domain).get(waiting.id).state == "PARKED"
    assert Items(layout, domain).get(finished.id).state == "ABANDONED"
    last = [e for e in events(layout, domain, "state") if e["item"] == waiting.id][-1]
    assert "unanswered for 2h" in last["data"]["note"]
    assert not any(e["type"] == "go" for e in EventStore(layout, domain).events())


# ------------------------------------------------------------------ runs and budgets


def test_runs_open_park_and_plan(layout: Layout, domain: Domain) -> None:
    config = configure(layout, domain)
    items = Items(layout, domain, OP, config)
    widget = items.create("widget", "W", {})
    stale = items.create("widget", "Stale", {})
    Escalations(layout, domain, DEV, config).raise_("q:stale", "answer me", stale.id)
    assert refused(lambda: Runs(layout, domain, DEV, config).start()).reason == (
        "orchestrator_only"
    )
    runs = Runs(layout, domain, ORCH, config)
    doc = runs.start(now=datetime.now(UTC) + timedelta(days=2))
    assert doc["run"]["level"] == "gated"
    assert [e["item"] for e in doc["parked"]] == [stale.id]
    rows = {row["id"]: row for row in doc["plan"]}
    assert rows[widget.id]["next"] == ["BUILD", "PARKED", "ABANDONED"]
    assert rows[stale.id]["state"] == "PARKED"
    assert (layout.state / RUN_FILE).is_file()
    assert RUN_FILE in (layout.state / ".gitignore").read_text()
    assert refused(runs.start).reason == "run_open"
    replaced = runs.start(replace=True)
    assert replaced["run"]["id"] != doc["run"]["id"]
    all_runs = list(fold_runs(EventStore(layout, domain).events()).values())
    assert [r.outcome for r in all_runs] == ["error", None]
    ended = runs.end("done", note="all quiet")
    assert (ended.outcome, ended.note) == ("done", "all quiet")
    assert ended.as_dict()["ended"] is not None
    assert not (layout.state / RUN_FILE).exists()
    assert Runs(layout, domain, config=config).status()["run"] is None
    assert refused(lambda: runs.end("done")).reason == "no_open_run"
    assert refused(lambda: runs.end("later")).reason == "invalid_outcome"
    assert refused(lambda: runs.end("done", note=" ")).reason == "invalid_note"
    assert refused(lambda: Runs(layout, domain, None, config).start()).code == INTERNAL


def test_the_plan_shows_what_items_wait_on(layout: Layout, domain: Domain) -> None:
    from teaimforge.gates import Gates  # noqa: PLC0415

    config = configure(layout, domain)
    items = Items(layout, domain, OP, config)
    item = items.create("widget", "W", {})
    Autonomy(layout, domain, ORCH, config).set("supervised", item_id=item.id)
    gate = Gates(layout, domain, ORCH, config).open("G2", item.id, "Ready?")
    Escalations(layout, domain, DEV, config).raise_("q", "help", item.id)
    [row] = Runs(layout, domain, config=config).status()["plan"]
    assert row["held"] == "supervised"
    assert row["autonomy"] == "supervised"
    assert row["waiting"][0] == f"gate {gate.id}"
    assert row["waiting"][1].startswith("escalation esc_")


def test_budgets_warn_once_and_never_stop(layout: Layout, domain: Domain) -> None:
    config = configure(layout, domain, "limits:\n  run_tool_calls: 2\n  run_minutes: 5\n")
    assert count_tool_call(domain, layout, config, "developer", "s1") == Counted()  # no run
    Runs(layout, domain, ORCH, config).start()
    assert count_tool_call(domain, layout, config, "developer", "s1") == Counted()
    assert count_tool_call(domain, layout, config, None, "s0") == Counted()
    counted = count_tool_call(domain, layout, config, "developer", "s1")
    assert counted.stop is None
    warning = counted.warning
    assert warning is not None
    assert "3 tool calls (limits.run_tool_calls is 2)" in warning
    assert "Work continues" in warning
    assert count_tool_call(domain, layout, config, "developer", "s1") == Counted()  # said once
    later = datetime.now(UTC) + timedelta(minutes=10)
    late = count_tool_call(domain, layout, config, "verifier", "s2", now=later).warning
    assert late is not None and "minutes (limits.run_minutes is 5)" in late
    budget = [e["data"] for e in events(layout, domain, "budget")]
    assert [(b["kind"], b["action"]) for b in budget] == [
        ("tool_calls", "warned"),
        ("minutes", "warned"),
    ]
    status = Runs(layout, domain, config=config).status()
    assert status["budget"]["tool_calls"] == 5
    assert status["budget"]["by_role"] == {"developer": 3, "orchestrator": 1, "verifier": 1}
    assert status["budget"]["warned"] == ["tool_calls", "minutes"]
    assert len(status["waiting"]) == 2
    ended = Runs(layout, domain, ORCH, config).end("budget")
    assert events(layout, domain, "run")[-1]["data"]["calls"] == 5
    assert ended.outcome == "budget"


def test_a_damaged_counter_is_ignored(layout: Layout, domain: Domain) -> None:
    config = configure(layout, domain)
    Runs(layout, domain, ORCH, config).start()
    (layout.state / RUN_FILE).write_text("{not json", encoding="utf-8")
    assert count_tool_call(domain, layout, config, "developer", "s1") == Counted()
    status = Runs(layout, domain, config=config).status()
    assert status["budget"]["tool_calls"] == 0


def test_tokens_are_reported_and_warn_once(layout: Layout, domain: Domain) -> None:
    config = configure(layout, domain, "limits:\n  tokens_per_item: 1000\n")
    item = Items(layout, domain, OP, config).create("widget", "W", {})
    runs = Runs(layout, domain, DEV, config)
    assert runs.report_tokens(item.id, 600) is None
    warning = runs.report_tokens(item.id, 600)
    assert warning is not None and "1200 tokens" in warning
    assert runs.report_tokens(item.id, 600) is None
    Runs(layout, domain, ORCH, config).start()
    runs.report_tokens(item.id, 1)
    assert "run_id" in events(layout, domain, "budget")[-1]["data"]
    assert refused(lambda: runs.report_tokens(item.id, 0)).reason == "invalid_tokens"
    assert refused(lambda: runs.report_tokens("WID-0099", 5)).reason == "item_not_found"
    nobody = Runs(layout, domain, None, config)
    assert refused(lambda: nobody.report_tokens(item.id, 5)).code == INTERNAL


def test_the_hook_passes_budget_warnings_on(layout: Layout, domain: Domain) -> None:
    configure(layout, domain, "limits:\n  run_tool_calls: 1\n")
    config = dict(load_config(layout, domain).data)
    Runs(layout, domain, ORCH, config).start()
    doc = {
        "cwd": str(layout.root),
        "session_id": "s1",
        "agent_type": "developer",
        "tool_name": "Read",
        "tool_input": {"file_path": str(layout.root / "README.md")},
    }
    assert lane_guard_hook(domain, doc).output() is None
    second = lane_guard_hook(domain, doc)
    assert second.decision is None
    assert second.output() == {"systemMessage": second.warning}
    assert second.warning is not None and "past its budget" in second.warning
    denied = HookDecision("deny", "no", warning="careful").output()
    assert denied is not None and denied["systemMessage"] == "careful"
    assert json.dumps(denied)


# ------------------------------------------------------------------ enforced budgets


def test_budgets_warn_by_default(layout: Layout, domain: Domain) -> None:
    assert configure(layout, domain)["limits"]["budget_mode"] == "warn"


def test_an_enforced_run_budget_stops_the_team(layout: Layout, domain: Domain) -> None:
    config = configure(layout, domain, "limits:\n  run_tool_calls: 1\n  budget_mode: enforce\n")
    Runs(layout, domain, ORCH, config).start()
    assert count_tool_call(domain, layout, config, "developer", "s1") == Counted()
    passed = count_tool_call(domain, layout, config, "developer", "s1")
    assert passed.warning is not None and "has stopped" in passed.warning
    assert passed.stop is not None and "work has stopped" in passed.stop
    again = count_tool_call(domain, layout, config, "verifier", "s2")
    assert again.warning is None and again.stop is not None  # refused, said once
    assert count_tool_call(domain, layout, config, None, "s0") == Counted()  # orchestrator
    assert count_tool_call(domain, layout, config, "operator", "c") == Counted()
    [event] = events(layout, domain, "budget")
    assert event["data"]["action"] == "stopped"
    doc = {
        "cwd": str(layout.root),
        "session_id": "s1",
        "agent_type": "developer",
        "tool_name": "Read",
        "tool_input": {"file_path": str(layout.root / "README.md")},
    }
    decision = lane_guard_hook(domain, doc)
    assert decision.decision == "deny"
    assert decision.reason is not None and "limits.budget_mode is enforce" in decision.reason
    main = {k: v for k, v in doc.items() if k != "agent_type"}
    assert lane_guard_hook(domain, main).decision is None  # the orchestrator's own session
    Runs(layout, domain, ORCH, config).end("budget")
    Runs(layout, domain, ORCH, config).start()  # a fresh run, a fresh budget
    assert lane_guard_hook(domain, doc).decision is None


def test_an_enforced_token_budget_holds_the_item(layout: Layout, domain: Domain) -> None:
    config = configure(layout, domain, "limits:\n  tokens_per_item: 1000\n  budget_mode: enforce\n")
    item = Items(layout, domain, OP, config).create("widget", "W", {})
    dev = Items(layout, domain, DEV, config)
    dev.move(item.id, "BUILD")
    warning = Runs(layout, domain, DEV, config).report_tokens(item.id, 1500)
    assert warning is not None and "cannot move it" in warning
    err = refused(lambda: dev.move(item.id, "ABANDONED", note="x"))
    assert (err.code, err.reason) == (ExitCode.REFUSED, "budget_exhausted")
    assert len(Escalations(layout, domain, config=config).open_ones()) == 1  # still said once
    assert dev.move(item.id, "PARKED", note="over budget")[0].state == "PARKED"
    assert Items(layout, domain, OP, config).move(item.id, "BUILD")[0].state == "BUILD"
    raised = {**config, "limits": {**config["limits"], "tokens_per_item": 5000}}
    assert Items(layout, domain, DEV, raised).move(item.id, "PARKED", note="ok")
    warned = {**config, "limits": {**config["limits"], "budget_mode": "warn"}}
    assert Items(layout, domain, DEV, warned).move(item.id, "BUILD")[0].state == "BUILD"


def test_unanswered_urgent_messages_are_escalated(layout: Layout, domain: Domain) -> None:
    from teaimforge.messages import Messages  # noqa: PLC0415

    config = configure(layout, domain, "messaging:\n  urgent_escalate_after: 1h\n")
    relay = Messages(layout, domain, ORCH, config)
    urgent = relay.send("verifier", "developer", "finding", "Login echoes", priority="urgent")
    relay.send("verifier", "developer", "finding", "Later", priority="normal")
    runs = Runs(layout, domain, ORCH, config)
    soon = runs.start(now=datetime.now(UTC) + timedelta(minutes=30))
    assert soon["waiting"] == []
    runs.end("done")
    later = runs.start(replace=True, now=datetime.now(UTC) + timedelta(hours=2))
    [esc] = later["waiting"]
    assert esc["subject"] == f"msg:{urgent.id}"
    assert "unanswered for over 1h" in esc["reason"]
    runs.start(replace=True, now=datetime.now(UTC) + timedelta(hours=3))
    assert len(Escalations(layout, domain, config=config).open_ones()) == 1  # said once
