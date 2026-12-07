# SPDX-License-Identifier: Apache-2.0
"""Standing approvals, signals, the intake role and waking up."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from teaimforge.approvals import Approvals, fold_approvals, parse_cover
from teaimforge.autonomy import Autonomy
from teaimforge.config import load_config
from teaimforge.domain import Domain
from teaimforge.errors import ExitCode, ForgeError
from teaimforge.escalations import Escalations
from teaimforge.events import EventStore
from teaimforge.gates import Gates
from teaimforge.identity import Identity, pin_role
from teaimforge.items import Items
from teaimforge.paths import Layout
from teaimforge.runs import Runs
from teaimforge.signals import Signals, due, pending

OP = Identity("operator", "console")
ORCH = Identity("orchestrator", "s0")
DEV = Identity("developer", "s1")
INTAKE = Identity("intake", "cron")
SOON = (datetime.now(UTC).date() + timedelta(days=30)).isoformat()


def refused(call: Any) -> ForgeError:
    with pytest.raises(ForgeError) as caught:
        call()
    return caught.value


def setup(
    layout: Layout, domain: Domain, extra: str = "", level: str = "delegated"
) -> dict[str, Any]:
    if extra:
        text = layout.config.read_text(encoding="utf-8")
        layout.config.write_text(text + extra, encoding="utf-8")
    config = dict(load_config(layout, domain).data)
    if level != "gated":
        Autonomy(layout, domain, OP, config).set(level)
    return config


def acting(domain: Domain) -> Domain:
    return replace(domain, actions=("restart-vm",))


# ------------------------------------------------------------------ what can be covered


def test_what_an_approval_may_cover(domain: Domain) -> None:
    labs = replace(domain, actions=("restart-vm",), desk_only_item_types=("gizmo",))
    assert parse_cover(labs, "gate:G2=accept@widget").text() == "gate:G2=accept@widget"
    assert parse_cover(labs, "gate:PEER=reject").text() == "gate:PEER=reject"
    assert parse_cover(labs, "action:restart-vm").action == "restart-vm"
    cases = [
        ("gate:NOPE=accept", "unknown_gate_kind"),
        ("gate:G2=maybe", "invalid_ruling"),
        ("gate:BUDGET=accept", "never_delegated"),  # desk-only kind
        ("gate:RISK=accept", "never_delegated"),  # needs a review date
        ("gate:G2=revise", "never_delegated"),  # needs a target
        ("gate:G2=accept@sprocket", "unknown_item_type"),
        ("gate:G2=accept@gizmo", "never_delegated"),  # desk-only item type
        ("action:reboot-world", "unknown_action"),
        ("anything", "invalid_cover"),
    ]
    for text, reason in cases:
        assert refused(lambda t=text: parse_cover(labs, t)).reason == reason, text
    with pytest.raises(ValueError, match="action names"):
        replace(domain, actions=("Restart VM",))


def test_granting_is_the_operators_at_the_desk(layout: Layout, domain: Domain) -> None:
    config = setup(layout, domain)
    op = Approvals(layout, domain, OP, config)
    granted = op.grant("peer-ok", "gate:PEER=accept", SOON, cap="2/day", note="small reviews")
    assert granted.as_dict()["status"] == "active"
    assert granted.as_dict()["covers"] == "gate:PEER=accept"
    assert (
        refused(
            lambda: Approvals(layout, domain, DEV, config).grant("x1", "gate:PEER=accept", SOON)
        ).reason
        == "operator_only"
    )
    cases = [
        (("peer-ok", "gate:PEER=accept", SOON), {}, "approval_exists"),
        (("x", "gate:PEER=accept", SOON), {}, "invalid_name"),
        (("y2", "gate:PEER=accept", "soon"), {}, "invalid_until"),
        (("y2", "gate:PEER=accept", date.today().isoformat()), {}, "invalid_until"),
        (("y2", "gate:PEER=accept", "2099-01-01"), {}, "invalid_until"),
        (("y2", "gate:PEER=accept", SOON), {"cap": "lots"}, "invalid_cap"),
        (("y2", "gate:PEER=accept", SOON), {"note": " "}, "invalid_note"),
        (("y2", "gate:PEER=accept", SOON), {"channel": "slack"}, "desk_only"),
    ]
    for args, kwargs, reason in cases:
        assert refused(lambda a=args, k=kwargs: op.grant(*a, **k)).reason == reason, reason
    ended = op.revoke("peer-ok", note="done", channel="slack")
    assert ended.as_dict()["status"] == "revoked"
    assert refused(lambda: op.revoke("peer-ok")).reason == "approval_ended"
    assert refused(lambda: op.revoke("nope")).reason == "approval_not_found"
    again = op.grant("peer-ok", "gate:PEER=reject", SOON)  # a name can be granted anew
    assert again.cover.ruling == "reject" and again.revoked is None
    assert (
        refused(lambda: Approvals(layout, domain, None, config).revoke("x")).code
        == ExitCode.INTERNAL
    )


# ------------------------------------------------------------------ gates under approval


def _peer(
    layout: Layout, domain: Domain, config: dict[str, Any], title: str = "W"
) -> tuple[str, str]:
    item = Items(layout, domain, OP, config).create("widget", title, {})
    gate = Gates(layout, domain, ORCH, config).open("PEER", item.id, "Small change")
    return item.id, gate.id


def test_a_role_rules_a_gate_under_an_approval(layout: Layout, domain: Domain) -> None:
    config = setup(layout, domain)
    Approvals(layout, domain, OP, config).grant(
        "peer-ok", "gate:PEER=accept@widget", SOON, cap="2/day"
    )
    team = Gates(layout, domain, ORCH, config)
    item_id, first = _peer(layout, domain, config)
    ruled = team.rule(first, "accept", channel="console", under="peer-ok")
    assert ruled.ruling is not None
    assert (ruled.ruling["approval"], ruled.ruling["channel"]) == ("peer-ok", "approval")
    used = [e for e in EventStore(layout, domain).events() if e["type"] == "approval"][-1]
    assert used["data"] == {"action": "used", "name": "peer-ok", "gate": first, "ruling": "accept"}
    assert used["item"] == item_id
    # other rulings, gate kinds and refusals
    _, second = _peer(layout, domain, config, "B")
    assert (
        refused(lambda: team.rule(second, "reject", channel="console", under="peer-ok")).reason
        == "not_covered"
    )
    assert refused(lambda: team.rule(second, "accept", channel="console")).reason == "operator_only"
    assert (
        refused(lambda: team.rule(second, "accept", channel="console", under="nope")).reason
        == "approval_not_found"
    )
    op = Gates(layout, domain, OP, config)
    assert (
        refused(lambda: op.rule(second, "accept", channel="console", under="peer-ok")).reason
        == "operator_needs_none"
    )
    team.rule(second, "accept", channel="console", under="peer-ok")
    _, third = _peer(layout, domain, config, "C")
    assert (
        refused(lambda: team.rule(third, "accept", channel="console", under="peer-ok")).reason
        == "approval_capped"
    )
    assert op.rule(third, "accept", channel="console").ruling  # the operator still can


def test_approvals_apply_only_when_delegated(layout: Layout, domain: Domain) -> None:
    config = setup(layout, domain)
    Approvals(layout, domain, OP, config).grant("peer-ok", "gate:PEER=accept", SOON)
    item_id, gate = _peer(layout, domain, config)
    Autonomy(layout, domain, ORCH, config).set("gated", item_id=item_id)
    err = refused(
        lambda: Gates(layout, domain, ORCH, config).rule(
            gate, "accept", channel="console", under="peer-ok"
        )
    )
    assert (err.code, err.reason) == (ExitCode.REFUSED, "not_delegated")
    assert not [
        e
        for e in EventStore(layout, domain).events()
        if e["type"] == "approval" and e["data"]["action"] == "used"
    ]


def test_expired_and_revoked_approvals_do_nothing(layout: Layout, domain: Domain) -> None:
    config = setup(layout, domain)
    ops = Approvals(layout, domain, OP, config)
    ops.grant("peer-ok", "gate:PEER=accept", SOON)
    ops.revoke("peer-ok")
    _, gate = _peer(layout, domain, config)
    team = Gates(layout, domain, ORCH, config)
    assert (
        refused(lambda: team.rule(gate, "accept", channel="console", under="peer-ok")).reason
        == "approval_ended"
    )
    later = datetime.now(UTC).date() + timedelta(days=60)
    ops.grant("old", "gate:PEER=accept", SOON)
    assert (
        fold_approvals(domain, EventStore(layout, domain).events())["old"].status(later)
        == "expired"
    )


def test_desk_only_gates_are_never_covered(layout: Layout, domain: Domain) -> None:
    config = setup(layout, domain)
    Approvals(layout, domain, OP, config).grant("peer-ok", "gate:PEER=accept", SOON)
    item = Items(layout, domain, OP, config).create("widget", "W", {"severity": "high"})
    desk = replace(domain, desk_only=("BUDGET", "SCRAP", "RISK-high", "PEER"))
    gate = Gates(layout, desk, ORCH, config).open("PEER", item.id, "x")
    err = refused(
        lambda: Gates(layout, desk, ORCH, config).rule(
            gate.id, "accept", channel="console", under="peer-ok"
        )
    )
    assert err.reason == "never_delegated"
    held = replace(domain, desk_only_item_types=("widget",))
    second = Items(layout, domain, OP, config).create("widget", "W2", {})
    other = Gates(layout, domain, ORCH, config).open("PEER", second.id, "y")
    err = refused(
        lambda: Gates(layout, held, ORCH, config).rule(
            other.id, "accept", channel="console", under="peer-ok"
        )
    )
    assert err.reason == "never_delegated"


# ------------------------------------------------------------------ actions


def test_actions_are_asked_for_and_recorded(layout: Layout, domain: Domain) -> None:
    labs = acting(domain)
    config = setup(layout, labs)
    item = Items(layout, labs, OP, config).create("widget", "VM 3", {})
    team = Approvals(layout, labs, ORCH, config)
    err = refused(lambda: team.use_action("restart-vm", item_id=item.id))
    assert (err.code, err.reason) == (ExitCode.REFUSED, "needs_approval")
    assert "no active standing approval covers it" in err.detail
    refused(lambda: team.use_action("restart-vm", item_id=item.id))
    assert len(Escalations(layout, labs, config=config).open_ones()) == 1  # said once
    Approvals(layout, labs, OP, config).grant(
        "vm-restarts", "action:restart-vm", SOON, cap="1/hour"
    )
    assert team.use_action("restart-vm", item_id=item.id, note="vm3 hung").name == "vm-restarts"
    err = refused(lambda: team.use_action("restart-vm", item_id=item.id))
    assert "reached its cap" in err.detail
    assert refused(lambda: team.use_action("format-disk")).reason == "unknown_action"
    assert (
        refused(lambda: team.use_action("restart-vm", item_id="WID-0099")).reason
        == "item_not_found"
    )
    assert (
        refused(
            lambda: Approvals(layout, labs, OP, config).use_action("restart-vm", item_id=item.id)
        ).reason
        == "operator_needs_none"
    )
    Autonomy(layout, labs, ORCH, config).set("gated")
    Approvals(layout, labs, OP, config).grant("vm-more", "action:restart-vm", SOON)
    err = refused(lambda: team.use_action("restart-vm"))
    assert "runs gated, so approvals do not apply" in err.detail


# ------------------------------------------------------------------ signals and waking


SIGNALS = """signals:
  nightly-ci:
    build_failed: {becomes: item, type: widget}
    flaky: {becomes: wake}
    broken_rule: {becomes: item, type: sprocket}
  advisories:
    new_cve: {becomes: escalate}
schedule:
  every: 6h
"""


def test_signals_become_what_the_config_says(layout: Layout, domain: Domain) -> None:
    config = setup(layout, domain, SIGNALS, level="unattended")
    intake = Signals(layout, domain, INTAKE, config)
    made = intake.post("nightly-ci", "build_failed", "main fails on test_login", "https://ci/run/9")
    assert made["item"] == "WID-0001"
    assert Items(layout, domain).get("WID-0001").title == "main fails on test_login"
    again = intake.post("nightly-ci", "build_failed", "still failing", "https://ci/run/9")
    assert again["duplicate_of"] == "WID-0001" and "item" not in again
    Items(layout, domain, OP, config).move("WID-0001", "ABANDONED", note="fixed upstream")
    reopened = intake.post("nightly-ci", "build_failed", "failing again", "https://ci/run/9")
    assert reopened["item"] == "WID-0002"
    cve = intake.post("advisories", "new_cve", "CVE in yaml parser", "https://nvd/CVE-1")
    assert cve["escalation"].startswith("esc_")
    assert intake.post("nightly-ci", "flaky", "flaky test seen")["becomes"] == "wake"
    assert len(pending(EventStore(layout, domain).events())) == 5
    for args, reason in [
        (("nightly-ci", "exploded", "x"), "undeclared_signal"),
        (("other", "build_failed", "x"), "undeclared_signal"),
        (("Nightly CI", "build_failed", "x"), "invalid_signal"),
        (("nightly-ci", "build_failed", ""), "invalid_summary"),
        (("nightly-ci", "build_failed", "x", "has space"), "invalid_ref"),
        (("nightly-ci", "broken_rule", "x"), "signal_rule_invalid"),
    ]:
        assert refused(lambda a=args: intake.post(*a)).reason == reason, reason
    assert (
        refused(
            lambda: Signals(layout, domain, DEV, config).post("nightly-ci", "flaky", "x")
        ).reason
        == "intake_only"
    )
    assert (
        refused(lambda: Signals(layout, domain, None, config).post("nightly-ci", "flaky", "x")).code
        == ExitCode.INTERNAL
    )


def test_only_an_unattended_team_wakes(layout: Layout, domain: Domain) -> None:
    config = setup(layout, domain, SIGNALS, level="gated")
    signals = Signals(layout, domain, INTAKE, config)
    assert signals.due() == (False, "the project runs gated; only an unattended team wakes itself")
    Autonomy(layout, domain, OP, config).set("unattended")
    assert signals.due() == (True, "no run yet and the schedule is every 6h")
    Runs(layout, domain, ORCH, config).start()
    assert signals.due()[1].endswith("is already open")
    Runs(layout, domain, ORCH, config).end("done")
    is_due, why = signals.due()
    assert not is_due and why.startswith("no signals waiting; next scheduled run in")
    assert signals.due(datetime.now(UTC) + timedelta(hours=7))[0]
    signals.post("nightly-ci", "flaky", "flaky test seen")
    assert signals.due() == (True, "1 signal(s) waiting, the last nightly-ci flaky")
    events = list(EventStore(layout, domain).events())
    unscheduled = {**config, "schedule": {"every": None}}
    Runs(layout, domain, ORCH, config).start()
    Runs(layout, domain, ORCH, config).end("done")
    assert due(EventStore(layout, domain).events(), unscheduled) == (
        False,
        "no signals waiting and no schedule set",
    )
    assert pending(events)


def test_intake_is_never_an_agent(domain: Domain) -> None:
    assert pin_role(domain, {"agent_type": "intake"}) is None
    assert "intake" in domain.all_roles
