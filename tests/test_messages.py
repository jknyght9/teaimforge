# SPDX-License-Identifier: Apache-2.0
"""Messages relayed by the orchestrator: pairs, outcomes and states."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pluginforge.config import parse_config
from pluginforge.domain import Domain, MessageRule
from pluginforge.errors import ExitCode, ForgeError
from pluginforge.identity import Identity
from pluginforge.messages import Messages, fold_messages, pair_allowed, parse_msg_id
from pluginforge.paths import Layout

ORCH = Identity("orchestrator", "s0")
DEV = Identity("developer", "s1")
VER = Identity("verifier", "s2")
NOW = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)


def refused(call: Any) -> ForgeError:
    with pytest.raises(ForgeError) as err:
        call()
    return err.value


@pytest.fixture
def relay(layout: Layout, domain: Domain) -> Messages:
    return Messages(layout, domain, ORCH)


def as_role(relay: Messages, who: Identity) -> Messages:
    return Messages(relay.layout, relay.domain, who, relay.config)


# --- pairs -------------------------------------------------------------------------


def test_pairs(domain: Domain) -> None:
    assert pair_allowed(domain, "verifier", "developer", "finding")
    assert pair_allowed(domain, "developer", "verifier", "question")
    assert not pair_allowed(domain, "developer", "verifier", "proposal")
    assert not pair_allowed(domain, "developer", "developer", "question")
    assert not pair_allowed(domain, "developer", "operator", "question")
    assert not pair_allowed(domain, "verifier", "developer", "finding", ["verifier>developer"])


def test_any_role_rules(domain: Domain) -> None:
    rules = (MessageRule(("*",), ("verifier",), ("finding",)),)
    open_domain = Domain(**{**domain.__dict__, "message_rules": rules})
    assert pair_allowed(open_domain, "developer", "verifier", "finding")
    assert not pair_allowed(open_domain, "verifier", "verifier", "finding")


@pytest.mark.parametrize(
    "rule",
    [MessageRule(("ceo",), ("developer",)), MessageRule((), ("developer",))],
)
def test_rules_name_domain_roles(domain: Domain, rule: MessageRule) -> None:
    with pytest.raises(ValueError, match="unknown roles"):
        Domain(**{**domain.__dict__, "message_rules": (rule,)})


def test_config_can_remove_pairs_but_not_invent_them(domain: Domain) -> None:
    base = "schema: 1\nproject: p\nmessaging:\n  pairs_remove: [{}]\n"
    config = parse_config(base.format("verifier>developer"), domain, Path("c.yaml"))
    assert config.data["messaging"]["pairs_remove"] == ["verifier>developer"]
    for bad in ("developer>operator", "developer-verifier", "verifier>verifier", "ceo>developer"):
        with pytest.raises(ForgeError) as err:
            parse_config(base.format(f'"{bad}"'), domain, Path("c.yaml"))
        assert err.value.reason == "config_invalid", bad


# --- sending -----------------------------------------------------------------------


def test_the_orchestrator_relays(relay: Messages) -> None:
    sent = relay.send("verifier", "developer", "finding", "  Login echoes the password  ")
    assert sent.id.startswith("msg_")
    assert (sent.sender, sent.to, sent.outcome, sent.state, sent.body) == (
        "verifier",
        "developer",
        "relayed",
        "sent",
        "Login echoes the password",
    )
    assert sent.label() == f"{sent.id} — verifier → developer — finding"
    event = list(relay.store.events())[-1]
    assert (event["type"], event["actor"]) == ("msg", "orchestrator")
    assert event["data"]["from"] == "verifier"


def test_a_denied_pair_is_recorded_as_blocked_then_refused(relay: Messages) -> None:
    err = refused(lambda: relay.send("developer", "verifier", "proposal", "Skip the check?"))
    assert (err.code, err.reason) == (ExitCode.REFUSED, "pair_denied")
    (message,) = relay.all().values()
    assert (message.outcome, message.reason, message.state) == ("blocked", "pair_denied", "blocked")
    assert message.id in err.detail


def test_messages_to_the_operator_point_to_gates(relay: Messages) -> None:
    err = refused(lambda: relay.send("developer", "operator", "question", "Ship it?"))
    assert err.reason == "pair_denied"
    assert "Use a gate, or ESC" in err.detail


@pytest.mark.parametrize("who", [DEV, VER, Identity("operator", "console")])
def test_only_the_orchestrator_sends(relay: Messages, who: Identity) -> None:
    err = refused(lambda: as_role(relay, who).send("verifier", "developer", "finding", "x"))
    assert (err.code, err.reason) == (ExitCode.REFUSED, "orchestrator_only")
    assert relay.all() == {}


@pytest.mark.parametrize(
    ("args", "kwargs", "reason"),
    [
        (("orchestrator", "developer", "question", "x"), {}, "unknown_role"),
        (("ceo", "developer", "question", "x"), {}, "unknown_role"),
        (("verifier", "ceo", "question", "x"), {}, "unknown_role"),
        (("verifier", "developer", "rumour", "x"), {}, "invalid_message"),
        (("verifier", "developer", "finding", "x"), {"priority": "asap"}, "invalid_message"),
        (("verifier", "developer", "finding", " "), {}, "invalid_body"),
        (("verifier", "developer", "finding", "é" * 4097), {}, "invalid_body"),
        (("verifier", "developer", "finding", "x"), {"reply_to": "msg_nope"}, "invalid_msg_id"),
    ],
)
def test_send_refusals(
    relay: Messages, args: tuple[str, str, str, str], kwargs: dict[str, Any], reason: str
) -> None:
    err = refused(lambda: relay.send(*args, **kwargs))
    assert (err.code, err.reason) == (ExitCode.USAGE, reason)


def test_answers_go_back_to_the_sender(relay: Messages) -> None:
    question = relay.send("developer", "verifier", "question", "Which browser?")
    answer = relay.send("verifier", "developer", "answer", "Chromium", reply_to=question.id)
    assert (answer.outcome, answer.reply_to) == ("answered", question.id)
    err = refused(lambda: relay.send("verifier", "developer", "answer", "x", reply_to=answer.id))
    assert err.reason == "reply_mismatch"
    missing = "msg_" + "0" * 26
    err = refused(lambda: relay.send("verifier", "developer", "finding", "x", reply_to=missing))
    assert (err.code, err.reason) == (ExitCode.NOT_FOUND, "msg_not_found")
    followup = relay.send("verifier", "developer", "finding", "And this", reply_to=question.id)
    assert followup.outcome == "relayed"


def test_pairs_removed_in_config_are_blocked(layout: Layout, domain: Domain) -> None:
    config = {"messaging": {"pairs_remove": ["verifier>developer"]}}
    relay = Messages(layout, domain, ORCH, config)
    assert refused(lambda: relay.send("verifier", "developer", "finding", "x")).reason == (
        "pair_denied"
    )


# --- states ------------------------------------------------------------------------


def test_deliver_then_ack(relay: Messages) -> None:
    sent = relay.send("verifier", "developer", "finding", "x")
    assert relay.set_state(sent.id, "delivered").state == "delivered"
    err = refused(lambda: relay.set_state(sent.id, "acked"))
    assert (err.reason, "recorded by developer" in err.detail) == ("wrong_role", True)
    assert as_role(relay, DEV).set_state(sent.id, "acked").state == "acked"
    err = refused(lambda: relay.set_state(sent.id, "delivered"))
    assert err.reason == "invalid_transition"
    assert [m.state for m in relay.all().values()] == ["acked"]


def test_snooze_and_wake(relay: Messages) -> None:
    sent = relay.send("verifier", "developer", "finding", "x")
    relay.set_state(sent.id, "delivered")
    dev = as_role(relay, DEV)
    until = (NOW + timedelta(hours=2)).isoformat()
    snoozed = dev.set_state(sent.id, "snoozed", until=until, now=NOW)
    assert (snoozed.state, snoozed.until) == ("snoozed", "2026-11-19T14:00:00Z")
    err = refused(lambda: relay.set_state(sent.id, "delivered", now=NOW + timedelta(hours=1)))
    assert err.reason == "still_snoozed"
    woken = relay.set_state(sent.id, "delivered", now=NOW + timedelta(hours=3))
    assert woken.state == "delivered"


@pytest.mark.parametrize(
    ("state", "until", "reason"),
    [
        ("read", None, "invalid_state"),
        ("snoozed", None, "invalid_until"),
        ("acked", "2030-01-01T00:00Z", "invalid_until"),
        ("snoozed", "tomorrow", "invalid_until"),
        ("snoozed", "2030-01-01T00:00", "invalid_until"),
        ("snoozed", "2020-01-01T00:00Z", "invalid_until"),
    ],
)
def test_state_refusals(relay: Messages, state: str, until: str | None, reason: str) -> None:
    sent = relay.send("verifier", "developer", "finding", "x")
    relay.set_state(sent.id, "delivered")
    err = refused(lambda: as_role(relay, DEV).set_state(sent.id, state, until=until, now=NOW))
    assert err.reason == reason


def test_blocked_messages_stay_blocked(relay: Messages) -> None:
    with pytest.raises(ForgeError):
        relay.send("developer", "verifier", "proposal", "x")
    (blocked,) = relay.all()
    assert refused(lambda: relay.set_state(blocked, "delivered")).reason == "invalid_transition"


def test_state_needs_a_known_message(relay: Messages) -> None:
    missing = "msg_" + "0" * 26
    assert refused(lambda: relay.set_state(missing, "delivered")).reason == "msg_not_found"
    assert refused(lambda: relay.set_state("bad", "delivered")).reason == "invalid_msg_id"
    assert parse_msg_id(missing) == missing


def test_writes_need_an_identity(layout: Layout, domain: Domain) -> None:
    err = refused(lambda: Messages(layout, domain).send("verifier", "developer", "finding", "x"))
    assert err.code == ExitCode.INTERNAL


def test_fold_ignores_states_for_unknown_messages() -> None:
    ts = "2026-11-19T00:00:00.000Z"
    events = [{"type": "msg_state", "ts": ts, "data": {"msg_id": "msg_x", "state": "acked"}}]
    assert fold_messages(events) == {}


def test_as_dict(relay: Messages) -> None:
    sent = relay.send("verifier", "developer", "finding", "x", priority="urgent")
    doc = sent.as_dict()
    assert (doc["from"], doc["priority"], doc["state"], doc["until"]) == (
        "verifier",
        "urgent",
        "sent",
        None,
    )
