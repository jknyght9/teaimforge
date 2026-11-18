# SPDX-License-Identifier: Apache-2.0
"""Pinned role identity and the identity hook."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from pluginforge.domain import CORE_ROLES, Domain
from pluginforge.errors import ExitCode, ForgeError
from pluginforge.events import EventStore
from pluginforge.identity import (
    CONSOLE_SESSION,
    HookDecision,
    identity_hook,
    pin_role,
    resolve,
    run_hook,
)

SESSION = "6f1c2a9e-0b7d-4e55-9a3c-1d2e3f405162"


def bash(command: str, agent_type: str | None = None, **extra: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "session_id": SESSION,
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command, "description": "x", **extra},
    }
    if agent_type is not None:
        doc["agent_type"] = agent_type
    return doc


# --- roles in the domain -----------------------------------------------------------


def test_core_roles_come_first(domain: Domain) -> None:
    assert domain.all_roles == (*CORE_ROLES, "developer", "verifier")


@pytest.mark.parametrize("roles", [("Developer",), ("operator",), ("a", "a"), ("dev_1",)])
def test_bad_role_declarations(roles: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="role"):
        Domain(name="x", title="X", state_dir=".x", env_prefix="X", roles=roles)


def test_store_refuses_an_actor_that_is_not_a_role(store: EventStore) -> None:
    with pytest.raises(ForgeError) as err:
        store.append("lesson", actor="intruder", session="s")
    assert err.value.code == ExitCode.DATA
    assert "unknown actor" in err.value.detail


# --- resolve -----------------------------------------------------------------------


def test_missing_identity(domain: Domain) -> None:
    with pytest.raises(ForgeError) as err:
        resolve(domain, {})
    assert (err.value.code, err.value.reason) == (ExitCode.REFUSED, "missing_identity")
    assert "TESTFORGE_ROLE" in err.value.detail


def test_unknown_role(domain: Domain) -> None:
    with pytest.raises(ForgeError) as err:
        resolve(domain, {"TESTFORGE_ROLE": "ceo"})
    assert err.value.reason == "unknown_role"
    assert "developer" in err.value.detail


def test_resolve_defaults_and_item(domain: Domain) -> None:
    ident = resolve(domain, {"TESTFORGE_ROLE": "operator"})
    assert (ident.role, ident.session, ident.item) == ("operator", CONSOLE_SESSION, None)
    ident = resolve(
        domain,
        {
            "TESTFORGE_ROLE": "developer",
            "TESTFORGE_SESSION": SESSION,
            "TESTFORGE_ITEM": "FEAT-0003",
        },
    )
    assert (ident.session, ident.item) == (SESSION, "FEAT-0003")


@pytest.mark.parametrize(
    ("env", "reason"),
    [
        ({"TESTFORGE_SESSION": "has space"}, "invalid_session"),
        ({"TESTFORGE_ITEM": "feat-3"}, "invalid_item"),
    ],
)
def test_resolve_rejects_bad_values(domain: Domain, env: dict[str, str], reason: str) -> None:
    with pytest.raises(ForgeError) as err:
        resolve(domain, {"TESTFORGE_ROLE": "developer", **env})
    assert err.value.reason == reason


def test_resolve_reads_the_process_environment(
    domain: Domain, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TESTFORGE_ROLE", "verifier")
    assert resolve(domain).role == "verifier"


# --- pin_role ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("agent_type", "role"),
    [
        (None, "orchestrator"),
        ("", "orchestrator"),
        ("developer", "developer"),
        ("testforge:verifier", "verifier"),
        ("orchestrator", "orchestrator"),
        ("operator", None),
        ("testforge:operator", None),
        ("Explore", None),
        ("general-purpose", None),
        ("otherforge:developer", None),
        (42, None),
    ],
)
def test_pin_role(domain: Domain, agent_type: object, role: str | None) -> None:
    hook_input = {} if agent_type is None else {"agent_type": agent_type}
    assert pin_role(domain, hook_input) == role


# --- identity_hook -----------------------------------------------------------------


@pytest.mark.parametrize(
    "hook_input",
    [
        {"tool_name": "Read", "tool_input": {"file_path": "/x"}},
        {"tool_name": "Bash", "tool_input": "not an object"},
        {"tool_name": "Bash", "tool_input": {"command": 7}},
        bash("git status"),
        bash("ls testforge/ && cat testforge.md"),
        bash("grep -r testforge src | head"),
        bash("echo 'unbalanced"),
        bash("env"),
        bash("FOO=1 BAR=2"),
    ],
)
def test_passes_calls_that_do_not_run_the_cli(domain: Domain, hook_input: dict[str, Any]) -> None:
    assert identity_hook(domain, hook_input) == HookDecision()


@pytest.mark.parametrize(
    ("command", "agent_type", "expected"),
    [
        (
            'testforge new feature "Fix #12; really"',
            "developer",
            "env -u TESTFORGE_ROLE -u TESTFORGE_SESSION TESTFORGE_ROLE=developer "
            f"TESTFORGE_SESSION={SESSION} testforge new feature 'Fix #12; really'",
        ),
        (
            "python3 -m testforge show FEAT-0001",
            None,
            "env -u TESTFORGE_ROLE -u TESTFORGE_SESSION TESTFORGE_ROLE=orchestrator "
            f"TESTFORGE_SESSION={SESSION} python3 -m testforge show FEAT-0001",
        ),
        (
            ".venv/bin/testforge list",
            "Explore",
            f"env -u TESTFORGE_ROLE -u TESTFORGE_SESSION TESTFORGE_SESSION={SESSION} "
            ".venv/bin/testforge list",
        ),
    ],
)
def test_rewrites_a_plain_cli_call(
    domain: Domain, command: str, agent_type: str | None, expected: str
) -> None:
    decision = identity_hook(domain, bash(command, agent_type, timeout=5000))
    assert decision.decision == "allow"
    assert decision.updated_input == {"command": expected, "description": "x", "timeout": 5000}


@pytest.mark.parametrize(
    "command",
    [
        "testforge list | head",
        "cd src && testforge new feature x",
        "testforge list > out.txt",
        "(testforge list)",
        'testforge show "$ID"',
        "testforge show `cat id`",
        "testforge show FEAT-0001\nrm -rf build",
        "FOO=1 testforge list",
        "env -u HOME testforge list",
        "uv run testforge list",
        "nohup testforge list &",
        "testforge new feature 'unbalanced",
    ],
)
def test_denies_the_cli_inside_a_larger_command(domain: Domain, command: str) -> None:
    decision = identity_hook(domain, bash(command, "developer"))
    assert decision.decision == "deny"
    assert decision.reason is not None and "on its own" in decision.reason


@pytest.mark.parametrize(
    "command",
    [
        "TESTFORGE_ROLE=operator testforge gate rule X accept",
        "export TESTFORGE_ROLE=operator",
        "unset TESTFORGE_SESSION",
        "echo $TESTFORGE_ROLE",
        "X=TESTFORGE_ROLE; echo hi",
    ],
)
def test_denies_any_mention_of_the_identity_variables(domain: Domain, command: str) -> None:
    decision = identity_hook(domain, bash(command, "developer"))
    assert decision.decision == "deny"
    assert decision.reason is not None and "set by the identity hook" in decision.reason


def test_denies_without_a_valid_session(domain: Domain) -> None:
    hook_input = bash("testforge list")
    hook_input["session_id"] = "bad session"
    assert identity_hook(domain, hook_input).decision == "deny"


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_rewritten_command_runs_with_the_pinned_role(domain: Domain, tmp_path: Path) -> None:
    fake = tmp_path / "testforge"
    fake.write_text('#!/bin/sh\necho "$TESTFORGE_ROLE|$TESTFORGE_SESSION|$*"\n')
    fake.chmod(0o700)
    decision = identity_hook(domain, bash(f"{fake} new feature 'a b'", "verifier"))
    assert decision.updated_input is not None
    result = subprocess.run(
        ["bash", "-c", decision.updated_input["command"]],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
        env={"PATH": "/usr/bin:/bin", "TESTFORGE_ROLE": "operator"},
    )
    assert result.stdout.strip() == f"verifier|{SESSION}|new feature a b"


# --- run_hook ----------------------------------------------------------------------


def test_run_hook_prints_nothing_when_it_has_no_opinion(domain: Domain) -> None:
    assert run_hook(domain, json.dumps(bash("git status"))) == ""


def test_run_hook_prints_the_decision(domain: Domain) -> None:
    doc = json.loads(run_hook(domain, json.dumps(bash("testforge list", "developer"))))
    specific = doc["hookSpecificOutput"]
    assert specific["hookEventName"] == "PreToolUse"
    assert specific["permissionDecision"] == "allow"
    assert specific["permissionDecisionReason"] == "testforge runs as developer"
    assert "TESTFORGE_ROLE=developer" in specific["updatedInput"]["command"]


@pytest.mark.parametrize("stdin", ["", "{not json", "[1, 2]"])
def test_run_hook_fails_closed(domain: Domain, stdin: str) -> None:
    doc = json.loads(run_hook(domain, stdin))
    assert doc["hookSpecificOutput"]["permissionDecision"] == "deny"
