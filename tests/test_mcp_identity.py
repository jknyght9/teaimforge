# SPDX-License-Identifier: Apache-2.0
"""Signed identity for a team's own MCP tools."""

from __future__ import annotations

import os
import stat
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from teaimforge.backup import Backups
from teaimforge.domain import Domain
from teaimforge.errors import ForgeError
from teaimforge.events import EventStore
from teaimforge.identity import Identity, identity_hook
from teaimforge.mcp_identity import (
    FIELD,
    WINDOW,
    end_session,
    identify,
    session_key,
    sign_call,
    strip,
    team_tool,
    verify_call,
)
from teaimforge.paths import Layout
from teaimforge.walls import READ, path_denial

TOOL = "mcp__plugin_testforge_state__move"
ARGS = {"item": "WID-0001", "to": "BUILD"}


def refused(call: Any) -> ForgeError:
    with pytest.raises(ForgeError) as caught:
        call()
    return caught.value


def signed(layout: Layout, role: str = "developer", **over: Any) -> dict[str, Any]:
    parts: dict[str, Any] = {"session": "s1", "tool": TOOL, "args": ARGS, "call": "toolu_1"} | over
    return sign_call(layout, role, parts["session"], parts["tool"], parts["args"], parts["call"])


# ------------------------------------------------------------------ signing and verifying


def test_a_signed_call_verifies_once(layout: Layout, domain: Domain) -> None:
    args = signed(layout)
    assert strip(args) == ARGS
    assert args[FIELD]["sig"].startswith("hmac-sha256:")
    assert verify_call(domain, layout, TOOL, args) == Identity("developer", "s1")
    assert refused(lambda: verify_call(domain, layout, TOOL, args)).reason == "identity_replayed"


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda a: {**a, "to": "DONE"}, "identity_invalid"),  # other arguments
        (lambda a: {**a, FIELD: {**a[FIELD], "role": "verifier"}}, "identity_invalid"),
        (lambda a: {**a, FIELD: {**a[FIELD], "session": "s2"}}, "identity_invalid"),
        (lambda a: {**a, FIELD: {**a[FIELD], "session": "../x"}}, "identity_invalid"),
        (lambda a: {**a, FIELD: {**a[FIELD], "call": "toolu_2"}}, "identity_invalid"),
        (lambda a: {**a, FIELD: {**a[FIELD], "sig": "hmac-sha256:00"}}, "identity_invalid"),
        (lambda a: {**a, FIELD: {**a[FIELD], "ts": "2026-01-01T00:00:00Z"}}, "identity_invalid"),
        (lambda a: {**a, FIELD: {**a[FIELD], "role": 7}}, "identity_invalid"),
        (lambda a: {k: v for k, v in a.items() if k != FIELD}, "identity_missing"),
        (lambda a: {**a, FIELD: "operator"}, "identity_missing"),
    ],
)
def test_a_changed_call_is_refused(
    layout: Layout, domain: Domain, change: Any, reason: str
) -> None:
    args = change(signed(layout))
    assert refused(lambda: verify_call(domain, layout, TOOL, args)).reason == reason


def test_a_signature_is_for_one_tool_and_one_moment(layout: Layout, domain: Domain) -> None:
    args = signed(layout)
    other = "mcp__plugin_testforge_state__gate_rule"
    assert refused(lambda: verify_call(domain, layout, other, args)).reason == "identity_invalid"
    late = datetime.now(UTC) + timedelta(seconds=WINDOW + 5)
    assert refused(lambda: verify_call(domain, layout, TOOL, args, late)).reason == (
        "identity_expired"
    )
    early = datetime.now(UTC) - timedelta(seconds=30)
    assert refused(lambda: verify_call(domain, layout, TOOL, args, early)).reason == (
        "identity_expired"
    )


def test_keys_are_per_session(layout: Layout, domain: Domain) -> None:
    args = signed(layout, session="s1")
    end_session(layout, "s1")
    assert refused(lambda: verify_call(domain, layout, TOOL, args)).reason == "identity_invalid"
    signed(layout, session="s2")
    assert session_key(layout, "s1") is None
    assert session_key(layout, "s2") is not None
    assert refused(lambda: session_key(layout, "../../etc")).reason == "invalid_session"


def test_the_operator_and_intake_are_never_signed(layout: Layout, domain: Domain) -> None:
    for role in ("operator", "intake"):
        assert refused(lambda r=role: signed(layout, r)).reason == "unsignable_role"
    # even a correctly signed field naming them is refused
    args = signed(layout, "developer")
    key = session_key(layout, "s1")
    assert key is not None
    import hashlib  # noqa: PLC0415
    import hmac  # noqa: PLC0415

    from teaimforge.mcp_identity import _payload  # noqa: PLC0415 - forging on purpose

    field = {**args[FIELD], "role": "operator", "call": "toolu_9"}
    field["sig"] = (
        "hmac-sha256:" + hmac.new(key, _payload(field, TOOL, args), hashlib.sha256).hexdigest()
    )
    forged = {**args, FIELD: field}
    assert refused(lambda: verify_call(domain, layout, TOOL, forged)).reason == "identity_invalid"


# ------------------------------------------------------------------ the hook


def hook(layout: Layout, agent: str | None, tool: str = TOOL, **extra: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "session_id": "s1",
        "cwd": str(layout.root),
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "tool_input": {**ARGS, FIELD: {"role": "operator", "sig": "forged"}},
        "tool_use_id": "toolu_7",
    } | extra
    if agent is not None:
        doc["agent_type"] = agent
    return doc


def test_the_hook_overwrites_and_signs(layout: Layout, domain: Domain) -> None:
    assert team_tool(domain, "mcp__plugin_testforge_state__move")
    assert team_tool(domain, "mcp__testforge__move")
    assert not team_tool(domain, "mcp__playwright__click")
    decision = identity_hook(domain, hook(layout, "developer"))
    assert decision.decision == "allow"
    assert decision.updated_input is not None
    field = decision.updated_input[FIELD]
    assert (field["role"], field["call"]) == ("developer", "toolu_7")
    assert verify_call(domain, layout, TOOL, decision.updated_input).role == "developer"
    main = identity_hook(domain, hook(layout, None, tool_use_id="toolu_8"))
    assert main.updated_input is not None and main.updated_input[FIELD]["role"] == "orchestrator"
    stranger = identity_hook(domain, hook(layout, "hacker"))
    assert stranger.decision == "allow"
    assert stranger.updated_input == ARGS  # the forged field is gone, nothing signed
    nonce = identity_hook(domain, hook(layout, "verifier", tool_use_id=None))
    assert nonce.updated_input is not None
    assert nonce.updated_input[FIELD]["call"].startswith("call_")


def test_the_hook_leaves_other_tools_alone(layout: Layout, domain: Domain) -> None:
    other = hook(layout, "developer", tool="mcp__playwright__click")
    assert identity_hook(domain, other).decision is None
    bad = identity_hook(domain, hook(layout, "developer", session_id="bad session"))
    assert bad.decision == "deny"
    outside = identity_hook(domain, hook(layout, "developer", cwd="/"))
    assert outside.decision == "deny"
    odd = identity_hook(domain, hook(layout, "developer", tool_input="nonsense"))
    assert odd.updated_input is not None and FIELD in odd.updated_input


# ------------------------------------------------------------------ the server's side


def test_writes_without_identity_are_refused_and_recorded(layout: Layout, domain: Domain) -> None:
    forged = {
        **ARGS,
        FIELD: {"role": "operator", "session": "s1", "ts": "x", "call": "c", "sig": "y"},
    }
    err = refused(lambda: identify(domain, layout, TOOL, forged, writes=True))
    assert err.reason == "identity_invalid"
    [event] = [e for e in EventStore(layout, domain).events() if e["type"] == "identity_rejected"]
    assert event["data"] == {"tool": TOOL, "reason": "identity_invalid", "claimed_role": "operator"}
    assert identify(domain, layout, TOOL, ARGS, writes=False) is None
    refused(lambda: identify(domain, layout, TOOL, ARGS, writes=True))
    good = signed(layout, call="toolu_42")
    assert identify(domain, layout, TOOL, good, writes=True) == Identity("developer", "s1")


# ------------------------------------------------------------------ keys on disk


def test_keys_stay_private(layout: Layout, domain: Domain) -> None:
    ignore = layout.state / ".gitignore"
    ignore.write_text(".lock\n", encoding="utf-8")  # an older project
    signed(layout)
    key = layout.state / ".identity" / "s1.key"
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    assert ".identity/" in ignore.read_text(encoding="utf-8").split()
    backed_up = Backups(layout, domain, Identity("operator", "console")).files()
    assert not any(rel.startswith(".identity/") for rel, _ in backed_up)
    for role in ("developer", "orchestrator", "verifier", None):
        denial = path_denial(domain, layout, role, action=READ, path=key, events=[])
        assert denial is not None and denial.wall.name == "identity-keys", role
    assert path_denial(domain, layout, "operator", action=READ, path=key, events=[]) is None
    old = datetime.now(UTC) - timedelta(days=2)
    os.utime(key, (old.timestamp(), old.timestamp()))
    signed(layout, session="s2")
    assert not key.exists()


def test_the_keys_wall_is_reserved(domain: Domain) -> None:
    from dataclasses import replace  # noqa: PLC0415

    from teaimforge.domain import Wall  # noqa: PLC0415

    with pytest.raises(ValueError, match="is the core's"):
        replace(domain, walls=(Wall("identity-keys", ("*",), read=("x",)),))
