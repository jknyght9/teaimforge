# SPDX-License-Identifier: Apache-2.0
"""Pinned role identity (CORE.md principle 4).

A role never says who it is. Identity comes from two places only:

* Claude Code's hook input. Inside a subagent, ``agent_type`` names the agent
  definition, and therefore the role. In the main session it is absent, and the
  caller is the orchestrator. :func:`pin_role` turns hook input into a role.
* The ``<PREFIX>_ROLE`` environment variable, which the ``identity`` hook sets
  on every CLI call it lets through. :func:`resolve` reads it.

:func:`identity_hook` is the PreToolUse decision that connects the two. It
rewrites a plain CLI call so it runs with the pinned role, and refuses any tool
call that tries to set the role itself.

Limit: the hook sees the command text, not the processes it starts. A script
that calls the CLI indirectly (``bash -c``, a file the role wrote) inherits the
session's environment rather than a pinned role. The signed identity on MCP
calls is the authoritative channel; this one stops accidents and casual
overrides.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Literal

from .domain import INTAKE, OPERATOR, ORCHESTRATOR, Domain
from .errors import ExitCode, ForgeError

#: Session used when a role is set by hand in a terminal.
CONSOLE_SESSION = "console"

_SESSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_ITEM = re.compile(r"^[A-Z]+-\d{4,}$")
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PYTHON = re.compile(r"^python(\d+(\.\d+)?)?$")
_OPERATORS = frozenset({";", "&", "&&", "|", "||", "|&", "(", ")", ";;", "&>", ">", ">>", "<"})
_WRAPPERS = frozenset({"env", "exec", "command", "nohup", "time", "nice", "sudo", "xargs"})
_RUNNERS = frozenset({"uv", "uvx", "pipx", "poetry", "pdm", "hatch"})
_FLAGS_WITH_VALUE = frozenset({"-u", "-g", "-n", "-C", "-S"})  # env -u X, sudo -u U, nice -n N


@dataclass(frozen=True)
class Identity:
    """Who is writing: the pinned role, the session, and optionally the item."""

    role: str
    session: str
    item: str | None = None


def resolve(domain: Domain, environ: Mapping[str, str] | None = None) -> Identity:
    """Read the pinned identity from the environment, or refuse (exit 2)."""
    env = os.environ if environ is None else environ
    role_var = domain.env("ROLE")
    role = env.get(role_var, "")
    if not role:
        raise ForgeError(
            ExitCode.REFUSED,
            "missing_identity",
            f"{role_var} is not set. Commands that write run under a role pinned by the "
            "identity hook; in a terminal, set it to 'operator'.",
        )
    if role not in domain.all_roles:
        raise ForgeError(
            ExitCode.REFUSED,
            "unknown_role",
            f"{role_var}={role!r} is not a role. Roles: {', '.join(domain.all_roles)}.",
        )
    session = env.get(domain.env("SESSION"), "") or CONSOLE_SESSION
    if not _SESSION.match(session):
        raise ForgeError(
            ExitCode.REFUSED, "invalid_session", f"{domain.env('SESSION')}={session!r}"
        )
    item = env.get(domain.env("ITEM"), "") or None
    if item is not None and not _ITEM.match(item):
        raise ForgeError(ExitCode.USAGE, "invalid_item", f"{domain.env('ITEM')}={item!r}")
    return Identity(role=role, session=session, item=item)


def pin_role(domain: Domain, hook_input: Mapping[str, Any]) -> str | None:
    """The role a tool call runs as, or ``None`` if the caller is not a team role.

    No ``agent_type`` means the main session: the orchestrator. A subagent is
    its role when its definition is named for one, bare (``developer``) or under
    this plugin (``codersforge:developer``). Other agents (``Explore``, another
    plugin's) get no role, so they can read but not write. ``operator`` is never
    pinned from an agent definition.
    """
    agent_type = hook_input.get("agent_type")
    if agent_type is None or agent_type == "":
        return ORCHESTRATOR
    if not isinstance(agent_type, str):
        return None
    name = agent_type.removeprefix(f"{domain.name}:")
    if ":" in name or name in (OPERATOR, INTAKE):
        return None
    return name if name in domain.all_roles else None


@dataclass(frozen=True)
class HookDecision:
    """A PreToolUse answer. ``decision=None`` means no opinion: normal permissions apply."""

    decision: Literal["allow", "deny"] | None = None
    reason: str | None = None
    updated_input: Mapping[str, Any] | None = None
    warning: str | None = None  # shown to the user; never changes the decision

    def output(self) -> dict[str, Any] | None:
        """The hook's stdout document, or ``None`` to print nothing."""
        if self.decision is None:
            return {"systemMessage": self.warning} if self.warning else None
        specific: dict[str, Any] = {
            "hookEventName": "PreToolUse",
            "permissionDecision": self.decision,
        }
        if self.reason:
            specific["permissionDecisionReason"] = self.reason
        if self.updated_input is not None:
            specific["updatedInput"] = dict(self.updated_input)
        doc: dict[str, Any] = {"hookSpecificOutput": specific}
        if self.warning:
            doc["systemMessage"] = self.warning
        return doc


PASS = HookDecision()


def _segments(tokens: list[str]) -> list[list[str]]:
    segments: list[list[str]] = [[]]
    for token in tokens:
        if token in _OPERATORS:
            segments.append([])
        else:
            segments[-1].append(token)
    return [s for s in segments if s]


def _program(segment: list[str]) -> list[str]:
    """The segment from its program onward, skipping assignments and wrappers."""
    i = 0
    while i < len(segment):
        token = segment[i]
        base = PurePosixPath(token).name
        if token in _FLAGS_WITH_VALUE:
            i += 2
        elif _ASSIGNMENT.match(token) or token.startswith("-") or base in _WRAPPERS:
            i += 1
        elif base in _RUNNERS and i + 1 < len(segment) and segment[i + 1] in {"run", "exec"}:
            i += 2
        else:
            return segment[i:]
    return []


def _cli_args(program: list[str], cli: str) -> list[str] | None:
    """If ``program`` runs the CLI, the command that does so; else ``None``."""
    if not program:
        return None
    if PurePosixPath(program[0]).name == cli:
        return program
    if (
        _PYTHON.match(PurePosixPath(program[0]).name)
        and len(program) >= 3
        and program[1] == "-m"
        and program[2] == cli
    ):
        return program
    return None


def identity_hook(domain: Domain, hook_input: Mapping[str, Any]) -> HookDecision:
    """Decide one PreToolUse call (CONTRACT §9).

    * Any Bash command that mentions the role or session variable is denied.
    * A Bash command that is only a CLI call is rewritten to run with the pinned
      role and session, and allowed.
    * A Bash command that runs the CLI inside a pipeline, chain, subshell or
      expansion is denied, with a reason that says how to run it.
    * Everything else passes with no opinion.
    """
    tool_name = hook_input.get("tool_name")
    if isinstance(tool_name, str) and tool_name.startswith("mcp__"):
        from .mcp_identity import mcp_hook, team_tool  # noqa: PLC0415 - it imports this module

        return mcp_hook(domain, hook_input) if team_tool(domain, tool_name) else PASS
    if tool_name != "Bash":
        return PASS
    tool_input = hook_input.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, Mapping) else None
    if not isinstance(command, str):
        return PASS
    cli = domain.name
    guarded = (domain.env("ROLE"), domain.env("SESSION"))
    if any(var in command for var in guarded):
        return HookDecision(
            "deny",
            f"{' and '.join(guarded)} are set by the identity hook. A tool call may not "
            "set, unset or read them.",
        )
    alone = (
        f"Run {cli} as a command on its own (no pipes, chains, redirects, subshells, "
        "variables or line breaks) so the identity hook can pin your role."
    )
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        if re.search(rf"(^|[^\w.-]){re.escape(cli)}($|[^\w.-])", command):
            return HookDecision("deny", alone)
        return PASS
    segments = _segments(tokens)
    invoking = [s for s in segments if _cli_args(_program(s), cli) is not None]
    if not invoking:
        return PASS
    simple = (
        len(segments) == 1
        and len(segments[0]) == len(tokens)
        and _cli_args(segments[0], cli) is not None
        and not any(ch in command for ch in "$`\n\r")
    )
    if not simple:
        return HookDecision("deny", alone)
    session = hook_input.get("session_id")
    if not (isinstance(session, str) and _SESSION.match(session)):
        return HookDecision("deny", "The identity hook could not read a valid session ID.")
    role = pin_role(domain, hook_input)
    pinned = ["env", "-u", guarded[0], "-u", guarded[1]]
    if role is not None:
        pinned.append(f"{guarded[0]}={role}")
    pinned.append(f"{guarded[1]}={session}")
    updated = dict(tool_input) if isinstance(tool_input, Mapping) else {}
    updated["command"] = shlex.join(pinned + tokens)
    who = f"as {role}" if role is not None else "with no role (read-only)"
    return HookDecision("allow", f"{cli} runs {who}", updated)


def run_hook(
    domain: Domain,
    stdin_text: str,
    hook: Callable[[Domain, Mapping[str, Any]], HookDecision] | None = None,
) -> str:
    """Hook entry point: hook input JSON in, hook output JSON (or nothing) out.

    ``hook`` defaults to :func:`identity_hook`. Fails closed: input that cannot
    be read, or a hook that fails, is denied rather than let through.
    """
    try:
        hook_input = json.loads(stdin_text)
        if not isinstance(hook_input, dict):
            raise TypeError("hook input is not an object")
        decision = (hook or identity_hook)(domain, hook_input)
    except (ValueError, TypeError) as exc:
        decision = HookDecision("deny", f"The hook could not read its input: {exc}")
    except ForgeError as err:
        decision = HookDecision("deny", f"The hook failed closed: {err.reason}: {err.detail}")
    doc = decision.output()
    return "" if doc is None else json.dumps(doc, sort_keys=True, separators=(",", ":"))
