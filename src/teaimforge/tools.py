# SPDX-License-Identifier: Apache-2.0
"""A team's commands as typed tools, for its MCP server.

Every command a team's command line offers becomes a tool with a JSON schema
built from the command's own arguments, so a team gets its MCP tools without
writing them, and a command it adds or replaces is a tool too. ``gate rule``
becomes ``gate_rule``; its ``ruling`` argument becomes a property of the schema,
with the same choices and help.

A call runs the very command the console runs, in the same process, with the
same checks. The only difference is how the caller is known: a writing tool
needs the signed identity the identity hook adds to each call
(:mod:`teaimforge.mcp_identity`), and is refused without it; a read-only tool
runs without one. The result is the command's JSON document.

Commands that are the operator's own, at the console, are not offered: ``init``,
``migrate``, ``backup``, ``restore``, the hooks, and the ``notify`` commands. A
team can leave out more with ``exclude``.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from .errors import ExitCode, ForgeError
from .mcp_identity import FIELD, identify, strip
from .output import Output
from .paths import Layout

if TYPE_CHECKING:  # pragma: no cover
    from .cli import App, Command

CONSOLE_ONLY = ("init", "migrate", "backup", "restore", "notify send", "notify test")
#: The options every command takes; a tool sets them itself.
_GLOBAL = frozenset({"help", "json", "quiet", "root"})


@dataclass(frozen=True)
class ToolSpec:
    """One command offered as a tool."""

    name: str  # gate_rule
    command: str  # gate rule
    description: str
    schema: dict[str, Any]
    writes: bool


def tool_name(command: str) -> str:
    return command.replace(" ", "_").replace("-", "_")


def _offered(app: App, exclude: Sequence[str]) -> list[Command]:
    skip = set(CONSOLE_ONLY) | set(exclude)
    return [c for n, c in app.commands.items() if n not in skip and not n.startswith("hook ")]


def _parser(app: App, command: Command) -> argparse.ArgumentParser:
    from .cli import _no_args, _Parser  # noqa: PLC0415 - cli imports this module

    parser = _Parser(prog=f"{app.prog} {command.name}", add_help=False)
    (command.build or _no_args)(parser)
    return parser


def _actions(parser: argparse.ArgumentParser) -> list[argparse.Action]:
    return [a for a in parser._actions if a.dest not in _GLOBAL]


def _is_flag(action: argparse.Action) -> bool:
    return isinstance(action, (argparse._StoreTrueAction, argparse._StoreFalseAction))


def _many(action: argparse.Action) -> bool:
    return isinstance(action, argparse._AppendAction) or action.nargs in ("*", "+")


def _property(action: argparse.Action) -> dict[str, Any]:
    if _is_flag(action):
        prop: dict[str, Any] = {"type": "boolean"}
    else:
        kind = "integer" if action.type is int else "number" if action.type is float else "string"
        prop = {"type": kind}
        if action.choices is not None:
            prop["enum"] = list(action.choices)
        if _many(action):
            prop = {"type": "array", "items": prop}
    if action.help and action.help != argparse.SUPPRESS:
        prop["description"] = action.help
    return prop


def _required(action: argparse.Action) -> bool:
    if action.option_strings:
        return bool(action.required)
    return action.nargs not in ("?", "*")


def schema_of(parser: argparse.ArgumentParser) -> dict[str, Any]:
    """The JSON schema of a command's arguments."""
    props = {a.dest: _property(a) for a in _actions(parser)}
    props[FIELD] = {
        "type": "object",
        "description": "Set by the identity hook; anything a caller puts here is replaced.",
    }
    required = [a.dest for a in _actions(parser) if _required(a)]
    schema: dict[str, Any] = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        schema["required"] = required
    return schema


def specs(app: App, exclude: Sequence[str] = ()) -> list[ToolSpec]:
    """The tools a team's server offers."""
    out = []
    for command in _offered(app, exclude):
        parser = _parser(app, command)
        out.append(
            ToolSpec(
                tool_name(command.name),
                command.name,
                command.help,
                schema_of(parser),
                command.writes,
            )
        )
    return out


def _text(value: Any) -> str:
    if isinstance(value, bool) or value is None or isinstance(value, (dict, list)):
        raise ForgeError(ExitCode.USAGE, "invalid_argument", f"{value!r} is not a plain value")
    return str(value)


def _values(action: argparse.Action, value: Any) -> list[str]:
    if _many(action):
        if not isinstance(value, list):
            raise ForgeError(ExitCode.USAGE, "invalid_argument", f"{action.dest} is a list")
        return [_text(v) for v in value]
    return [_text(value)]


def argv_for(parser: argparse.ArgumentParser, args: Mapping[str, Any]) -> list[str]:
    """Command-line words for a tool's arguments (validated again by the parser)."""
    actions = {a.dest: a for a in _actions(parser)}
    unknown = sorted(set(args) - set(actions))
    if unknown:
        raise ForgeError(ExitCode.USAGE, "invalid_argument", f"unknown: {', '.join(unknown)}")
    options: list[str] = []
    positionals: list[str] = []
    for dest, action in actions.items():
        if dest not in args or args[dest] is None:
            continue
        value = args[dest]
        if not action.option_strings:
            positionals.extend(_values(action, value))
            continue
        flag = max(action.option_strings, key=len)
        if _is_flag(action):
            if not isinstance(value, bool):
                raise ForgeError(ExitCode.USAGE, "invalid_argument", f"{dest} is true or false")
            if value != isinstance(action, argparse._StoreFalseAction):
                options.append(flag)
        elif isinstance(action, argparse._AppendAction):
            options.extend(f"{flag}={v}" for v in _values(action, value))
        elif _many(action):
            options.append(flag)
            options.extend(_values(action, value))
        else:
            options.append(f"{flag}={_text(value)}")
    return [*options, "--", *positionals] if positionals else options


def full_names(app: App, server: str, name: str) -> tuple[str, str]:
    """The names Claude may call a tool by: from a plugin, or from a project's config."""
    team = app.domain.name
    return (f"mcp__plugin_{team}_{server}__{name}", f"mcp__{team}__{name}")


def call(  # noqa: PLR0913 - one call's context
    app: App,
    layout: Layout,
    server: str,
    name: str,
    arguments: Mapping[str, Any],
    *,
    exclude: Sequence[str] = (),
    now: datetime | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Run one tool. Returns ``(ok, document)``; the document is the command's JSON."""
    commands = {tool_name(c.name): c for c in _offered(app, exclude)}
    command = commands.get(name)
    if command is None:
        err = ForgeError(ExitCode.NOT_FOUND, "unknown_tool", f"no tool {name!r}")
        return False, err.envelope()
    buffer, errors = io.StringIO(), io.StringIO()
    out = Output(prog=app.prog, json_mode=True, stdout=buffer, stderr=errors)
    try:
        parser = _parser(app, command)
        ns = parser.parse_args(argv_for(parser, strip(arguments)))
        ns.command_name = command.name
        ns.root = str(layout.root)
        ns.json = True
        needs = app.needs_identity(ns)
        who = identify(
            app.domain, layout, full_names(app, server, name), arguments, writes=needs, now=now
        )
        # Nothing may reach the real stdout: it carries the MCP protocol.
        with contextlib.redirect_stdout(errors):
            code = app.run_as(ns, out, who if needs else None)
    except ForgeError as err:
        return False, err.envelope()
    text = buffer.getvalue().strip()
    document = json.loads(text) if text else {}
    return code == 0, document


__all__ = ["CONSOLE_ONLY", "FIELD", "ToolSpec", "argv_for", "call", "schema_of", "specs"]
