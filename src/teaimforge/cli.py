# SPDX-License-Identifier: Apache-2.0
"""The command line every team shares.

A team builds one :class:`App` from its ``Domain`` and gets every generic
command: ``init``, ``new``, ``move``, ``rename``, ``assign``, ``show``, ``list``,
``ledger``, ``reindex``, ``archive``, ``verify``, ``migrate``, ``backup``,
``restore``, and the ``gate``, ``finding``, ``insight``, ``msg`` and ``hook``
groups. A team adds to it through a few hooks rather than copying it:

- ``new_options`` and ``new_fields``: extra options on ``new`` and the rule that
  turns them into the new item's front-matter;
- ``list_filters``: front-matter fields ``list`` can filter on (``--NAME VALUE``);
- ``show_fields``: front-matter fields ``show`` prints when set;
- ``commands``: commands of the team's own, or a replacement for a core one.

Every write runs under a pinned identity, resolved before anything else;
commands that write nothing run without one.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, NoReturn

from . import charter, notify
from .approvals import Approvals
from .archive import Archiver, kept_dir
from .autonomy import INHERIT, LEVELS, Autonomy, Level
from .backup import Backups
from .config import init_project, load_config
from .domain import INTAKE, Domain
from .errors import ExitCode, ForgeError
from .escalations import Escalations
from .events import EventStore
from .findings import RESOLUTIONS, Findings
from .gates import Gate, Gates
from .identity import Identity, resolve, run_hook
from .index import Index, require_type
from .insights import Insights
from .items import Item, Items
from .ledger import Ledger
from .mcp_identity import end_session
from .messages import KINDS as MSG_KINDS
from .messages import PRIORITIES as MSG_PRIORITIES
from .messages import STATES as MSG_STATES
from .messages import Messages
from .migrate import Migrator, Plan
from .output import Output
from .paths import Layout, find_root
from .runs import OUTCOMES as RUN_OUTCOMES
from .runs import Runs
from .signals import Signals
from .views import describe_item
from .walls import lane_guard_hook

Builder = Callable[[argparse.ArgumentParser], None]
NewFields = Callable[[argparse.Namespace, Items, Identity], dict[str, Any]]
_DASH = " — "

#: Commands that run without a pinned identity: they write no events.
NO_IDENTITY = frozenset(
    {
        "init",
        "verify",
        "show",
        "list",
        "gate list",
        "hook identity",
        "hook lane-guard",
        "hook charter",
        "hook notify",
        "hook session-end",
        "notify test",
        "notify send",
        "autonomy show",
        "run status",
        "run due",
        "inbox",
        "approval list",
    }
)
#: The only writing command the intake role may run.
INTAKE_OK = frozenset({"signal post"})
#: Commands that write nothing when given ``--check``.
CHECK_ONLY = frozenset({"ledger", "migrate"})


class _Parser(argparse.ArgumentParser):
    """An argparse parser that raises instead of printing and exiting with 2."""

    def error(self, message: str) -> NoReturn:
        raise ForgeError(ExitCode.USAGE, "usage", message)


@dataclass
class Context:
    """What a command handler gets: the app, its arguments, output and pinned identity."""

    app: App
    args: argparse.Namespace
    out: Output
    identity: Identity | None = None
    code: int = 0  # a handler may set a non-error exit code (``run due``)

    @property
    def domain(self) -> Domain:
        return self.app.domain

    def who(self) -> Identity:
        """The pinned identity; an internal error if the command was not given one."""
        if self.identity is None:
            raise ForgeError(ExitCode.INTERNAL, "no_identity", f"{self.args.command_name} wrote")
        return self.identity

    def emit(
        self,
        store: EventStore,
        event_type: str,
        data: Mapping[str, Any] | None = None,
        *,
        item: str | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        """Append an event as the pinned identity. There is no way to name another actor."""
        who = self.who()
        return store.append(
            event_type, actor=who.role, session=who.session, data=data, item=item, title=title
        )

    def root(self) -> Path | None:
        root = getattr(self.args, "root", None)
        return Path(root) if root else None

    def layout(self) -> tuple[Layout, Mapping[str, Any]]:
        """The project's layout and validated config."""
        layout = find_root(self.domain, explicit=self.root())
        return layout, load_config(layout, self.domain).data

    def items(self) -> Items:
        layout, config = self.layout()
        return Items(layout, self.domain, self.identity, config)


Handler = Callable[[Context], None]


@dataclass(frozen=True)
class Command:
    """One command as typed (``"gate rule"``), its arguments and its handler."""

    name: str
    help: str
    run: Handler
    build: Builder | None = None
    group_help: str = ""  # for the first command of a new group
    writes: bool = True  # False: runs without a pinned identity and writes no events


def _no_args(_: argparse.ArgumentParser) -> None:
    """Command takes no arguments."""


def _id(p: argparse.ArgumentParser, name: str = "id", help_text: str = "item ID") -> None:
    p.add_argument(name, metavar=name.upper(), help=help_text)


class App:
    """A team's command line: the core commands plus the team's hooks."""

    def __init__(  # noqa: PLR0913 - each hook is optional and named
        self,
        domain: Domain,
        *,
        version: str,
        description: str,
        new_options: Builder | None = None,
        new_fields: NewFields | None = None,
        list_filters: Sequence[str] = (),
        show_fields: Sequence[str] = (),
        commands: Sequence[Command] = (),
    ) -> None:
        self.domain = domain
        self.version = version
        self.description = description
        self.new_options = new_options
        self.new_fields = new_fields
        self.list_filters = tuple(list_filters)
        self.show_fields = tuple(show_fields)
        unknown = sorted(set(self.list_filters) - set(domain.item_schema))
        if unknown:
            raise ValueError(f"list_filters: not item fields: {', '.join(unknown)}")
        self.commands: dict[str, Command] = {c.name: c for c in _core_commands(self)}
        self.commands.update({c.name: c for c in commands})
        self.handlers: dict[str, Handler] = {name: c.run for name, c in self.commands.items()}

    @property
    def prog(self) -> str:
        return self.domain.name

    def command_names(self) -> list[str]:
        return list(self.commands)

    def needs_identity(self, args: argparse.Namespace) -> bool:
        """Whether a parsed command must run under a pinned role."""
        if args.command_name in CHECK_ONLY:
            return not args.check
        command = self.commands.get(args.command_name)
        return command.writes if command else True

    def _global_options(self) -> _Parser:
        """Options accepted both before and after the command name."""
        common = _Parser(add_help=False, argument_default=argparse.SUPPRESS)
        common.add_argument("--json", action="store_true", help="one JSON document on stdout")
        common.add_argument(
            "--root",
            metavar="PATH",
            help=f"repository root (default: nearest {self.domain.state_dir}/)",
        )
        common.add_argument("--quiet", action="store_true", help="errors only")
        return common

    def build_parser(self) -> argparse.ArgumentParser:
        common = self._global_options()
        parser = _Parser(
            prog=self.prog,
            description=self.description,
            epilog="commands:\n" + "\n".join(f"  {name}" for name in self.commands),
            formatter_class=argparse.RawDescriptionHelpFormatter,
            parents=[common],
        )
        parser.add_argument("--version", action="version", version=f"{self.prog} {self.version}")
        sub = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)
        groups: dict[str, Any] = {}
        for name, command in self.commands.items():
            head, _, tail = name.partition(" ")
            if tail:
                if head not in groups:
                    g = sub.add_parser(head, help=command.group_help, parents=[common])
                    groups[head] = g.add_subparsers(
                        dest="subcommand", metavar="SUBCOMMAND", required=True
                    )
                p = groups[head].add_parser(tail, help=command.help, parents=[common])
            else:
                p = sub.add_parser(name, help=command.help, parents=[common])
            (command.build or _no_args)(p)
            p.set_defaults(command_name=name)
        return parser

    def run(self, args: argparse.Namespace, out: Output) -> int:
        """Dispatch a parsed command: pin identity first, so a refusal comes before anything."""
        identity = resolve(self.domain) if self.needs_identity(args) else None
        return self.run_as(args, out, identity)

    def run_as(self, args: argparse.Namespace, out: Output, identity: Identity | None) -> int:
        """Dispatch a parsed command as ``identity``, already established by the caller."""
        if identity is not None and identity.role == INTAKE and args.command_name not in INTAKE_OK:
            raise ForgeError(
                ExitCode.REFUSED,
                "intake_only",
                f"the intake role only posts signals; '{args.command_name}' is not for it",
            )
        handler = self.handlers.get(args.command_name)
        if handler is None:
            raise ForgeError(
                ExitCode.INTERNAL,
                "not_implemented",
                f"'{args.command_name}' is not implemented in this release",
            )
        ctx = Context(self, args, out, identity)
        handler(ctx)
        if identity is not None:  # the command wrote: send what it raised, after its lock
            _send_quietly(ctx)
        return ctx.code

    def main(self, argv: Sequence[str] | None = None) -> int:
        """Entry point. Returns the process exit code."""
        arguments = list(sys.argv[1:] if argv is None else argv)
        out = Output(prog=self.prog, json_mode="--json" in arguments)
        try:
            args = self.build_parser().parse_args(arguments)
            out = Output(
                prog=self.prog,
                json_mode=getattr(args, "json", False),
                quiet=getattr(args, "quiet", False),
            )
            code = self.run(args, out)
        except ForgeError as err:
            out.error(err)
            return int(err.code)
        except Exception as exc:  # last resort: never show a traceback by default
            if os.environ.get(self.domain.env("DEBUG")) == "1":
                raise
            detail = f"{type(exc).__name__}: {exc}"
            out.error(ForgeError(ExitCode.INTERNAL, "internal_error", detail))
            return int(ExitCode.INTERNAL)
        return code


# ------------------------------------------------------------------ builders


@dataclass(frozen=True)
class _Builders:
    """Argument builders that need the app (its domain and hooks)."""

    app: App
    _types: tuple[str, ...] = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_types", tuple(t.name for t in self.app.domain.item_types))

    def init(self, p: argparse.ArgumentParser) -> None:
        p.add_argument("--project", metavar="NAME", help="project name (default: the folder name)")

    def new(self, p: argparse.ArgumentParser) -> None:
        p.add_argument("type", choices=self._types, help="item type")
        p.add_argument("title", help="short title, 1-80 characters")
        if self.app.new_options:
            self.app.new_options(p)

    def move(self, p: argparse.ArgumentParser) -> None:
        _id(p)
        p.add_argument("state", metavar="STATE", help="target state")
        p.add_argument("--note")

    def rename(self, p: argparse.ArgumentParser) -> None:
        _id(p)
        p.add_argument("title", help="new title")

    def assign(self, p: argparse.ArgumentParser) -> None:
        _id(p)
        p.add_argument("role", help="role name")
        p.add_argument("--task")

    def list(self, p: argparse.ArgumentParser) -> None:
        p.add_argument("--type", choices=self._types)
        p.add_argument("--state", metavar="STATE")
        for name in self.app.list_filters:
            p.add_argument(f"--{name.replace('_', '-')}", dest=f"where_{name}", metavar="VALUE")
        if self.app.domain.parent_fields:
            p.add_argument("--parent", metavar="ID", help="only the children of this item")
        p.add_argument("--open", action="store_true", help="only items still being worked on")

    def check(self, p: argparse.ArgumentParser) -> None:
        p.add_argument("--check", action="store_true", help="report only; change nothing")

    def gate_open(self, p: argparse.ArgumentParser) -> None:
        kinds = tuple(k.name for k in self.app.domain.gate_kinds)
        p.add_argument("kind", choices=kinds, metavar="KIND", help="gate kind")
        p.add_argument("id", nargs="?", metavar="ID", help="item ID; omit for a project gate")
        p.add_argument("--summary", required=True, help="what is being decided, 1-200 characters")
        p.add_argument("--option", action="append", default=[], help="an answer offered")

    def gate_rule(self, p: argparse.ArgumentParser) -> None:
        _id(p, "gate", "gate ID, e.g. WID-0001:REVIEW:1")
        p.add_argument("ruling", metavar="RULING", help="one of the gate kind's rulings")
        targets = sorted({t for k in self.app.domain.gate_kinds for t in k.revise_targets})
        p.add_argument("--target", choices=targets or None, help="where a revise ruling sends it")
        p.add_argument("--note", help="required by some rulings")
        p.add_argument(
            "--review-by", metavar="YYYY-MM-DD", help="when an accepted risk is reviewed"
        )
        p.add_argument("--party", help="who a risk is shared with or transferred to")
        p.add_argument(
            "--channel", choices=self.app.domain.all_channels, help="where the ruling was made"
        )
        p.add_argument(
            "--under", metavar="APPROVAL", help="a team role ruling under a standing approval"
        )

    def gate_list(self, p: argparse.ArgumentParser) -> None:
        p.add_argument("--open", action="store_true", help="only gates awaiting a ruling")
        p.add_argument("--item", metavar="ID", help="only gates on this item")

    def finding_add(self, p: argparse.ArgumentParser) -> None:
        _id(p)
        p.add_argument("summary")
        p.add_argument("--severity", choices=self.app.domain.severities, required=True)
        p.add_argument("--rule", metavar="RULE-ID")
        p.add_argument("--at", metavar="PLACE", help="path, path:line, path#anchor or path@mm:ss")

    def finding_resolve(self, p: argparse.ArgumentParser) -> None:
        _id(p, "finding", "finding ID")
        p.add_argument("--how", choices=RESOLUTIONS, required=True)

    def insight_add(self, p: argparse.ArgumentParser) -> None:
        p.add_argument("summary")
        p.add_argument("--from", dest="from_item", metavar="ID")
        p.add_argument("--tag", action="append", default=[])

    def msg_send(self, p: argparse.ArgumentParser) -> None:
        p.add_argument("body", help="the message, at most 8 KiB; put larger content in a file")
        p.add_argument("--from", dest="sender", required=True, metavar="ROLE", help="who said it")
        p.add_argument("--to", required=True, metavar="ROLE", help="who it is for")
        p.add_argument("--kind", choices=MSG_KINDS, required=True)
        p.add_argument("--priority", choices=MSG_PRIORITIES, default="normal")
        p.add_argument("--reply-to", metavar="MSG-ID")

    def msg_state(self, p: argparse.ArgumentParser) -> None:
        _id(p, "msg", "message ID")
        p.add_argument("state", choices=MSG_STATES)
        p.add_argument("--until", metavar="TIMESTAMP", help="required with snoozed")

    def autonomy_show(self, p: argparse.ArgumentParser) -> None:
        p.add_argument("--item", metavar="ID", help="an item's level instead of the project's")

    def autonomy_set(self, p: argparse.ArgumentParser) -> None:
        p.add_argument("level", choices=(*LEVELS, INHERIT), metavar="LEVEL", help=", ".join(LEVELS))
        p.add_argument("--item", metavar="ID", help="hold one item lower (inherit releases it)")
        p.add_argument(
            "--channel", choices=self.app.domain.all_channels, help="where the decision was made"
        )
        p.add_argument("--note")

    def go(self, p: argparse.ArgumentParser) -> None:
        _id(p)
        p.add_argument("--to", metavar="STATE", help="only this move (default: its next move)")
        p.add_argument(
            "--channel", choices=self.app.domain.all_channels, help="where the decision was made"
        )
        p.add_argument("--note")

    def approval_grant(self, p: argparse.ArgumentParser) -> None:
        p.add_argument("name", help="a short name, e.g. chore-merges")
        p.add_argument("--covers", required=True, help="gate:KIND=RULING[@TYPE] or action:NAME")
        p.add_argument("--until", required=True, metavar="YYYY-MM-DD", help="when it ends")
        p.add_argument("--max", metavar="N/PERIOD", help="cap, e.g. 5/day (hour, day, week)")
        p.add_argument("--note")
        p.add_argument(
            "--channel", choices=self.app.domain.all_channels, help="where the decision was made"
        )

    def approval_revoke(self, p: argparse.ArgumentParser) -> None:
        p.add_argument("name")
        p.add_argument("--note")
        p.add_argument(
            "--channel", choices=self.app.domain.all_channels, help="where the decision was made"
        )

    def approval_use(self, p: argparse.ArgumentParser) -> None:
        p.add_argument("action", help="a declared action, e.g. restart-vm")
        p.add_argument("--item", metavar="ID")
        p.add_argument("--note")

    def signal_post(self, p: argparse.ArgumentParser) -> None:
        p.add_argument("source", help="as declared under signals in config.yaml")
        p.add_argument("kind")
        p.add_argument("--summary", required=True, help="one line")
        p.add_argument("--ref", help="a link or ID; repeats while its item is open add nothing")

    def run_start(self, p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--replace", action="store_true", help="end a run that was cut off, then start"
        )

    def run_end(self, p: argparse.ArgumentParser) -> None:
        p.add_argument("outcome", choices=RUN_OUTCOMES)
        p.add_argument("--note")

    def esc_raise(self, p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "subject", help="what it is about, e.g. dep:FEAT-0001 (said once per subject)"
        )
        p.add_argument("--reason", required=True, help="one line: what the team needs from you")
        p.add_argument("--item", metavar="ID")

    def esc_resolve(self, p: argparse.ArgumentParser) -> None:
        _id(p, "escalation", "escalation ID")
        p.add_argument("--note", required=True)

    def budget_report(self, p: argparse.ArgumentParser) -> None:
        _id(p)
        p.add_argument("--tokens", type=int, required=True)

    def backup(self, p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--to", metavar="DIR", help="folder outside the project (default: backup.dir)"
        )
        p.add_argument(
            "--recipient",
            action="append",
            default=[],
            metavar="KEY",
            help="age or SSH public key that can decrypt it; repeatable "
            "(default: backup.recipients)",
        )

    def restore(self, p: argparse.ArgumentParser) -> None:
        p.add_argument("archive", metavar="ARCHIVE")
        p.add_argument("--identity", required=True, metavar="FILE", help="age identity file")


def _core_commands(app: App) -> list[Command]:
    b = _Builders(app)
    state = app.domain.state_dir
    commands = [
        Command("init", f"create {state}/ for this repository", _cmd_init, b.init),
        Command("new", "create an item", _cmd_new, b.new),
        Command("move", "move an item to another state", _cmd_move, b.move),
        Command("rename", "rename an item", _cmd_rename, b.rename),
        Command("assign", "assign an item to a role", _cmd_assign, b.assign),
        Command("show", "show an item, its state, gates, findings and history", _cmd_show, _id),
        Command("list", "list items in ID order", _cmd_list, b.list),
        Command("ledger", "regenerate LEDGER.md", _cmd_ledger, b.check),
        Command("reindex", "rebuild the index from the event log", _cmd_reindex),
        Command("archive", "roll up a closed item", _cmd_archive, _id),
        Command("verify", "check the event log's hash chain", _cmd_verify),
        Command("migrate", "upgrade schema versions", _cmd_migrate, b.check),
        Command("backup", f"write an encrypted archive of {state}/", _cmd_backup, b.backup),
        Command("restore", "restore an archive and verify it", _cmd_restore, b.restore),
        Command(
            "gate open",
            "open a gate on an item or the project",
            _cmd_gate_open,
            b.gate_open,
            "open, rule and list gates",
        ),
        Command("gate rule", "rule on a gate (operator only)", _cmd_gate_rule, b.gate_rule),
        Command("gate list", "list gates", _cmd_gate_list, b.gate_list),
        Command(
            "finding add",
            "add a finding to an item",
            _cmd_finding_add,
            b.finding_add,
            "record and resolve findings",
        ),
        Command("finding resolve", "resolve a finding", _cmd_finding_resolve, b.finding_resolve),
        Command("msg send", "send a message", _cmd_msg_send, b.msg_send, "relay messages"),
        Command("msg state", "record a message state change", _cmd_msg_state, b.msg_state),
        Command(
            "insight add", "add an insight", _cmd_insight_add, b.insight_add, "record insights"
        ),
        Command(
            "autonomy show",
            "show the project's autonomy, or an item's",
            _cmd_autonomy_show,
            b.autonomy_show,
            "how much the team does without asking",
        ),
        Command(
            "autonomy set",
            "change autonomy (lowering is immediate; only the operator raises, at the desk)",
            _cmd_autonomy_set,
            b.autonomy_set,
        ),
        Command("go", "let a supervised item make its next move (operator)", _cmd_go, b.go),
        Command(
            "run start",
            "open a run: park what went unanswered, then show the work plan",
            _cmd_run_start,
            b.run_start,
            "one wake-up of the team",
        ),
        Command("run status", "the open run, its budget and the work plan", _cmd_run_status),
        Command("run end", "close the open run with its outcome", _cmd_run_end, b.run_end),
        Command(
            "run due",
            "exit 0 if an unattended team should wake now (a signal, or its schedule), else 1",
            _cmd_run_due,
        ),
        Command(
            "approval grant",
            "approve a class of routine decisions until a date (operator, at the desk)",
            _cmd_approval_grant,
            b.approval_grant,
            "standing approvals: decisions made once",
        ),
        Command(
            "approval revoke",
            "end a standing approval now (operator)",
            _cmd_approval_revoke,
            b.approval_revoke,
        ),
        Command("approval list", "standing approvals and their use", _cmd_approval_list),
        Command(
            "approval use",
            "ask before a declared action; recorded, or refused and escalated",
            _cmd_approval_use,
            b.approval_use,
        ),
        Command(
            "signal post",
            "report something from outside the team (intake, orchestrator, operator)",
            _cmd_signal_post,
            b.signal_post,
            "signals from outside",
        ),
        Command("inbox", "what is waiting on the operator", _cmd_inbox),
        Command(
            "escalation raise",
            "tell the operator the team is blocked on them (said once per subject)",
            _cmd_esc_raise,
            b.esc_raise,
            "raise and resolve escalations",
        ),
        Command(
            "escalation resolve", "close an escalation (operator)", _cmd_esc_resolve, b.esc_resolve
        ),
        Command(
            "budget report",
            "record tokens spent on an item (advisory)",
            _cmd_budget_report,
            b.budget_report,
            "report spend",
        ),
        Command(
            "hook identity",
            "PreToolUse: pin the caller's role",
            _cmd_hook_identity,
            group_help="Claude Code hook entry points (read hook input on stdin)",
        ),
        Command(
            "hook lane-guard", "PreToolUse: deny reads and writes behind a wall", _cmd_hook_lane
        ),
        Command(
            "hook charter",
            "SessionStart / SubagentStart: give the agent the core's and the team's rules",
            _cmd_hook_charter,
        ),
        Command(
            "hook notify",
            "SessionStart / UserPromptSubmit: show what is waiting on the operator",
            _cmd_hook_notify,
        ),
        Command("hook session-end", "SessionEnd: remove the session's signing key", _cmd_hook_end),
        Command(
            "notify send",
            "send what Slack has not had yet (also runs after every writing command)",
            _cmd_notify_send,
            group_help="notifications to the operator",
        ),
        Command("notify test", "send a test message to Slack", _cmd_notify_test),
    ]
    return [replace(c, writes=c.name not in NO_IDENTITY) for c in commands]


# ------------------------------------------------------------------ handlers


def _where(items: Items, item: Item) -> str:
    """``ID — title — path``."""
    path = items.file(item).relative_to(items.layout.root)
    return f"{item.label()}{_DASH}{path}"


def _cmd_init(ctx: Context) -> None:
    domain = ctx.domain
    layout = init_project(ctx.root() or Path.cwd(), domain, ctx.args.project)
    repo = (layout.state / ".git").is_dir()
    history = (
        "It is a git repository of its own."
        if repo
        else "WARNING: git was not found, so it has no history; install git and run `git init` "
        f"in {domain.state_dir}/."
    )
    ctx.out.result(
        {"ok": True, "root": str(layout.root), "state": str(layout.state), "git": repo},
        f"Initialized {domain.state_dir}/ in {layout.root}. It is private: "
        f"{domain.state_dir}/ is in .gitignore and is never committed. {history}",
    )


def _cmd_verify(ctx: Context) -> None:
    layout, _ = ctx.layout()
    result = EventStore(layout, ctx.domain).verify()
    if not result.ok:
        raise ForgeError(
            ExitCode.DATA,
            "chain_broken",
            f"{layout.events} line {result.line}: {result.reason} "
            f"({result.events} events before it are intact)",
        )
    noun = "event" if result.events == 1 else "events"
    ctx.out.result(
        {"ok": True, "events": result.events},
        f"Event log intact: {result.events} {noun}, hash chain verified.",
    )


def _cmd_new(ctx: Context) -> None:
    items = ctx.items()
    hook = ctx.app.new_fields
    fields = hook(ctx.args, items, ctx.who()) if hook else {}
    item = items.create(ctx.args.type, ctx.args.title, fields)
    ctx.out.result(item.as_dict(), f"Created {_where(items, item)}")


def _cmd_rename(ctx: Context) -> None:
    item, old = ctx.items().rename(ctx.args.id, ctx.args.title)
    if old == item.title:
        ctx.out.result(item.as_dict(), f"Unchanged: {item.label()}")
    else:
        ctx.out.result(item.as_dict(), f"Renamed {item.label()} (was: {old})")


def _cmd_move(ctx: Context) -> None:
    item, old = ctx.items().move(ctx.args.id, ctx.args.state, ctx.args.note)
    ctx.out.result({**item.as_dict(), "from": old}, f"Moved {item.label()}: {old} → {item.state}")


def _cmd_assign(ctx: Context) -> None:
    item = ctx.items().assign(ctx.args.id, ctx.args.role, ctx.args.task)
    ctx.out.result(item.as_dict(), f"Assigned {item.label()} to {item.assignee}")


def _cmd_archive(ctx: Context) -> None:
    layout, config = ctx.layout()
    done = Archiver(layout, ctx.domain, ctx.who(), config).archive(ctx.args.id)
    rollup = (layout.state / done.item.path).relative_to(layout.root)
    removed = f"{ctx.domain.state_dir}/{done.removed}"
    if done.finished:
        message = f"Finished archiving {done.item.label()}: removed {removed}, kept {rollup}"
    else:
        count = len(done.files)
        noun = "file" if count == 1 else "files"
        message = (
            f"Archived {done.item.label()} ({done.previous_state}) → {rollup}; "
            f"{count} {noun} rolled up, {removed} removed"
        )
        if done.kept:
            beside = f"{ctx.domain.state_dir}/{kept_dir(done.item.id)}/"
            message += f"\nKept beside it in {beside}: {', '.join(done.kept)}"
    ctx.out.result(done.as_dict(), message)


def _gates(ctx: Context) -> Gates:
    layout, config = ctx.layout()
    return Gates(layout, ctx.domain, ctx.identity, config)


def _gate_line(gate: Gate, titles: Mapping[str, str]) -> str:
    """``GATE-ID — summary — on ID — title — status``; desk-only is marked."""
    on = f"{_DASH}on {gate.item}{_DASH}{titles.get(gate.item, '?')}" if gate.item else ""
    desk = " (desk-only)" if gate.desk_only else ""
    return f"{gate.id}{_DASH}{gate.summary}{on}{_DASH}{gate.status()}{desk}"


def _titles(ctx: Context, gates: Gates) -> dict[str, str]:
    return {i.id: i.title for i in Items(gates.layout, ctx.domain).all().values()}


def _cmd_gate_open(ctx: Context) -> None:
    gates = _gates(ctx)
    gate = gates.open(ctx.args.kind, ctx.args.id, ctx.args.summary, ctx.args.option)
    ctx.out.result(gate.as_dict(), f"Opened {_gate_line(gate, _titles(ctx, gates))}")


def _cmd_gate_rule(ctx: Context) -> None:
    gates = _gates(ctx)
    who = ctx.who()
    channel = ctx.args.channel or ("tui" if who.session == "tui" else "console")
    gate = gates.rule(
        ctx.args.gate,
        ctx.args.ruling,
        under=ctx.args.under,
        channel=channel,
        target=ctx.args.target,
        note=ctx.args.note,
        review_by=ctx.args.review_by,
        party=ctx.args.party,
    )
    ctx.out.result(gate.as_dict(), f"Ruled {_gate_line(gate, _titles(ctx, gates))}")


def _cmd_gate_list(ctx: Context) -> None:
    gates = _gates(ctx)
    found = [
        g
        for g in gates.all().values()
        if (not ctx.args.open or g.is_open) and (ctx.args.item is None or g.item == ctx.args.item)
    ]
    titles = _titles(ctx, gates)
    lines = [_gate_line(g, titles) for g in found] or ["No gates."]
    ctx.out.result({"gates": [g.as_dict() for g in found]}, "\n".join(lines))


def _cmd_finding_add(ctx: Context) -> None:
    layout, _ = ctx.layout()
    found = Findings(layout, ctx.domain, ctx.identity).add(
        ctx.args.id, ctx.args.severity, ctx.args.summary, rule=ctx.args.rule, at=ctx.args.at
    )
    where = f" at {found.at}" if found.at else ""
    ctx.out.result(
        found.as_dict(), f"Raised {found.id}{_DASH}{found.severity}{_DASH}{found.summary}{where}"
    )


def _cmd_finding_resolve(ctx: Context) -> None:
    layout, _ = ctx.layout()
    found = Findings(layout, ctx.domain, ctx.identity).resolve(ctx.args.finding, ctx.args.how)
    ctx.out.result(
        found.as_dict(), f"Resolved {found.id}{_DASH}{found.summary}{_DASH}{found.status()}"
    )


def _cmd_insight_add(ctx: Context) -> None:
    layout, _ = ctx.layout()
    insight = Insights(layout, ctx.domain, ctx.identity).add(
        ctx.args.summary, from_item=ctx.args.from_item, tags=ctx.args.tag
    )
    ctx.out.result(insight.as_dict(), f"Recorded {insight.label()}")


def _cmd_msg_send(ctx: Context) -> None:
    layout, config = ctx.layout()
    message = Messages(layout, ctx.domain, ctx.identity, config).send(
        ctx.args.sender,
        ctx.args.to,
        ctx.args.kind,
        ctx.args.body,
        priority=ctx.args.priority,
        reply_to=ctx.args.reply_to,
    )
    ctx.out.result(message.as_dict(), f"Relayed {message.label()}{_DASH}{message.outcome}")


def _cmd_msg_state(ctx: Context) -> None:
    layout, config = ctx.layout()
    message = Messages(layout, ctx.domain, ctx.identity, config).set_state(
        ctx.args.msg, ctx.args.state, until=ctx.args.until
    )
    until = f" until {message.until}" if message.until else ""
    ctx.out.result(message.as_dict(), f"{message.label()}{_DASH}{message.state}{until}")


def _show_insight(ctx: Context, layout: Layout) -> None:
    insight = Insights(layout, ctx.domain).all().get(ctx.args.id)
    if insight is None:
        raise ForgeError(ExitCode.NOT_FOUND, "insight_not_found", f"no insight {ctx.args.id}")
    tags = f" [{', '.join(insight.tags)}]" if insight.tags else ""
    source = f"{_DASH}from {insight.from_item}" if insight.from_item else ""
    ctx.out.result(insight.as_dict(), f"{insight.label()}{tags}{source}")


def _cmd_show(ctx: Context) -> None:
    layout, _ = ctx.layout()
    if ctx.args.id.startswith("INSIGHT-"):
        _show_insight(ctx, layout)
        return
    view = describe_item(list(EventStore(layout, ctx.domain).events()), ctx.domain, ctx.args.id)
    item = view.item
    path = (layout.state / item.path).relative_to(layout.root)
    facts = [item.type, item.state]
    facts += [
        f"{name} {item.fields[name]}" for name in ctx.app.show_fields if item.fields.get(name)
    ]
    if item.assignee:
        facts.append(f"assigned {item.assignee}")
    lines = [f"{item.label()}{_DASH}{path}", "  " + " · ".join(facts)]
    sections = (
        ("Gates", [f"{g.id}{_DASH}{g.summary}{_DASH}{g.status()}" for g in view.gates]),
        (
            "Findings",
            [
                f"{f.id}{_DASH}{f.severity}{_DASH}{f.summary}{_DASH}{f.status()}"
                for f in view.findings
            ],
        ),
        ("Insights", [x.label() for x in view.insights]),
        ("Children", [f"{c.id}{_DASH}{c.title}{_DASH}{c.state}" for c in view.children]),
        (
            "History",
            [
                f"{h['ts'][:16].replace('T', ' ')} {h['actor']}: {h['from']} → {h['to']}"
                for h in view.history
            ],
        ),
    )
    for title, rows in sections:
        if rows:
            lines.append(f"{title}:")
            lines.extend(f"  {row}" for row in rows)
    ctx.out.result(view.as_dict(), "\n".join(lines))


def _cmd_list(ctx: Context) -> None:
    layout, _ = ctx.layout()
    require_type(ctx.domain, ctx.args.type)
    where = {
        name: value
        for name in ctx.app.list_filters
        if (value := getattr(ctx.args, f"where_{name}", None)) is not None
    }
    found = Index(layout, ctx.domain).items(
        type_name=ctx.args.type,
        state=ctx.args.state,
        where=where,
        parent=getattr(ctx.args, "parent", None),
        open_only=ctx.args.open,
    )
    lines = [_DASH.join((i.id, i.title, i.state, i.type)) for i in found] or ["No items."]
    ctx.out.result({"items": [i.as_dict() for i in found]}, "\n".join(lines))


def _cmd_reindex(ctx: Context) -> None:
    layout, _ = ctx.layout()
    index = Index(layout, ctx.domain)
    repair = index.reindex()
    count = len(index.items())
    lines = [f"Rebuilt the index: {count} items."]
    if repair.states_fixed:
        lines.append(f"Front-matter corrected from the log: {', '.join(repair.states_fixed)}")
    if repair.files_recreated:
        lines.append(f"Item files recreated from the log: {', '.join(repair.files_recreated)}")
    if repair.archives_damaged:
        # A rollup is the only copy of a closed item's files: never rebuilt, always loud.
        raise ForgeError(
            ExitCode.DATA,
            "archive_damaged",
            "missing or not matching the log: "
            + ", ".join(f"{ctx.domain.state_dir}/archive/{i}.md" for i in repair.archives_damaged)
            + "; restore them from a backup",
        )
    doc = {
        "items": count,
        "states_fixed": list(repair.states_fixed),
        "files_recreated": list(repair.files_recreated),
        "archives_damaged": [],
    }
    ctx.out.result(doc, "\n".join(lines))


def _cmd_ledger(ctx: Context) -> None:
    layout, config = ctx.layout()
    domain = ctx.domain
    ledger = Ledger(layout, domain, str(config["project"]))
    events = list(EventStore(layout, domain).events())
    names = [f"{domain.state_dir}/{name}" for name in ledger.paths()]
    if ctx.args.check:
        stale = ledger.stale(events)
        if stale:
            raise ForgeError(
                ExitCode.REFUSED,
                "ledger_stale",
                f"out of date: {', '.join(stale)}; run `{domain.name} ledger`",
            )
        ctx.out.result({"stale": []}, f"Current: {', '.join(names)}")
        return
    changed = ledger.write(events)
    message = f"Wrote {', '.join(changed)}" if changed else f"Already current: {', '.join(names)}"
    ctx.out.result({"changed": changed}, message)


def _cmd_backup(ctx: Context) -> None:
    layout, config = ctx.layout()
    domain = ctx.domain
    settings = config["backup"]
    to = ctx.args.to or settings["dir"]
    if not to:
        raise ForgeError(
            ExitCode.USAGE,
            "no_backup_dir",
            "name a folder outside the project: --to DIR, or backup.dir in config.yaml",
        )
    recipients = ctx.args.recipient or list(settings["recipients"])
    made = Backups(layout, domain, ctx.who()).create(Path(to), recipients, str(config["project"]))
    noun = "recipient" if made.recipients == 1 else "recipients"
    message = (
        f"Backed up {domain.state_dir}/ ({made.events} events, {made.files} files) "
        f"→ {made.path}, encrypted to {made.recipients} {noun}"
    )
    if not made.chain_ok:
        message += f"\nWARNING: the event log's hash chain is broken; run `{domain.name} verify`"
    ctx.out.result(made.as_dict(), message)


def _cmd_restore(ctx: Context) -> None:
    domain = ctx.domain
    layout = Layout.at(ctx.root() or Path.cwd(), domain)
    done = Backups(layout, domain, ctx.who()).restore(
        Path(ctx.args.archive), Path(ctx.args.identity)
    )
    ctx.out.result(
        done.as_dict(),
        f"Restored {domain.state_dir}/ from {done.archive.name} (made {done.created}): "
        f"{done.events} events and {done.files} files verified",
    )


def describe_plan(plan: Plan) -> str:
    """``3 events, 2 item files (WID-0001, WID-0002), config.yaml``."""
    parts = []
    if plan.events:
        parts.append(f"{plan.events} event{'s' if plan.events != 1 else ''}")
    if plan.items:
        ids = ", ".join(i for i, _ in plan.items)
        parts.append(f"{len(plan.items)} item file{'s' if len(plan.items) != 1 else ''} ({ids})")
    if plan.config:
        parts.append("config.yaml")
    parts += [f"{name} (retired)" for name in plan.retired]
    return ", ".join(parts)


def _cmd_migrate(ctx: Context) -> None:
    layout, config = ctx.layout()
    domain = ctx.domain
    migrator = Migrator(layout, domain, ctx.identity, config)
    if ctx.args.check:
        plan = migrator.plan()
        if not plan.empty:
            raise ForgeError(
                ExitCode.REFUSED,
                "migration_needed",
                f"older than this release: {describe_plan(plan)}; "
                f"run `{domain.name} migrate` as the operator",
            )
        ctx.out.result(plan.as_dict(), "Nothing to migrate: every record is current")
        return
    done = migrator.run()
    if done.backup is None:
        ctx.out.result(done.as_dict(), "Nothing to migrate: every record is current")
        return
    ctx.out.result(
        done.as_dict(),
        f"Migrated {describe_plan(done.plan)}. Originals are in {domain.state_dir}/{done.backup}/",
    )


def _channel(ctx: Context) -> str:
    who = ctx.who()
    return str(ctx.args.channel or ("tui" if who.session == "tui" else "console"))


def _level_line(level: Level) -> str:
    held = f" (held below the project's {level.project})" if level.level != level.project else ""
    return f"{level.level}{held}"


def _cmd_autonomy_show(ctx: Context) -> None:
    layout, config = ctx.layout()
    autonomy = Autonomy(layout, ctx.domain, config=config)
    level = autonomy.level(ctx.args.item)
    whose = ctx.args.item or "The project"
    lines = [f"{whose} runs {_level_line(level)}."]
    if ctx.args.item is None:
        lines += [f"{item_id} is held at {held}." for item_id, held in autonomy.held().items()]
    ctx.out.result({**level.as_dict(), "held_items": autonomy.held()}, "\n".join(lines))


def _cmd_autonomy_set(ctx: Context) -> None:
    layout, config = ctx.layout()
    level = Autonomy(layout, ctx.domain, ctx.who(), config).set(
        ctx.args.level, item_id=ctx.args.item, channel=_channel(ctx), note=ctx.args.note
    )
    whose = ctx.args.item or "The project"
    ctx.out.result(level.as_dict(), f"{whose} now runs {_level_line(level)}.")


def _cmd_go(ctx: Context) -> None:
    layout, config = ctx.layout()
    given = Autonomy(layout, ctx.domain, ctx.who(), config).go(
        ctx.args.id, to=ctx.args.to, channel=_channel(ctx), note=ctx.args.note
    )
    move = f"its move to {given['to']}" if given["to"] else "its next move"
    ctx.out.result(
        given, f"Go-ahead given: {given['item']}{_DASH}{given['title']} may make {move}."
    )


def _plan_lines(doc: Mapping[str, Any]) -> list[str]:
    lines = []
    for row in doc["plan"]:
        held = f", held at {row['held']}" if row["held"] else ""
        waiting = f"; waiting on {', '.join(row['waiting'])}" if row["waiting"] else ""
        lines.append(
            f"  {row['id']}{_DASH}{row['title']}{_DASH}{row['state']}{held}"
            f" → {', '.join(row['next']) or 'nothing'}{waiting}"
        )
    return lines or ["  No open items."]


def _run_lines(doc: Mapping[str, Any]) -> list[str]:
    budget = doc.get("budget")
    if not budget:
        return []
    over = f"; PAST BUDGET: {', '.join(budget['warned'])}" if budget["warned"] else ""
    return [
        f"Budget: {budget['tool_calls']}/{budget['run_tool_calls']} tool calls, "
        f"{budget['minutes']}/{budget['run_minutes']} minutes{over}"
    ]


def _waiting_lines(doc: Mapping[str, Any]) -> list[str]:
    waiting = doc["waiting"]
    if not waiting:
        return ["Nothing is waiting on the operator."]
    return [f"Waiting on the operator ({len(waiting)}):"] + [
        f"  {e['id']}{_DASH}{e['item'] + _DASH if e['item'] else ''}{e['reason']}" for e in waiting
    ]


def _cmd_run_start(ctx: Context) -> None:
    layout, config = ctx.layout()
    doc = Runs(layout, ctx.domain, ctx.who(), config).start(replace=ctx.args.replace)
    run = doc["run"]
    lines = [f"Started {run['id']} at {doc['autonomy']['level']}."]
    lines += [
        f"Parked {e['item']}{_DASH}{e['title']}: {e['id']} went unanswered." for e in doc["parked"]
    ]
    lines += ["Open items:", *_plan_lines(doc), *_waiting_lines(doc)]
    ctx.out.result(doc, "\n".join(lines))


def _cmd_run_status(ctx: Context) -> None:
    layout, config = ctx.layout()
    doc = Runs(layout, ctx.domain, config=config).status()
    run = doc["run"]
    head = (
        f"Run {run['id']} is open (started {run['started']}, {doc['autonomy']['level']})."
        if run
        else f"No run is open ({doc['autonomy']['level']})."
    )
    lines = [head, *_run_lines(doc), "Open items:", *_plan_lines(doc), *_waiting_lines(doc)]
    ctx.out.result(doc, "\n".join(lines))


def _cmd_run_end(ctx: Context) -> None:
    layout, config = ctx.layout()
    run = Runs(layout, ctx.domain, ctx.who(), config).end(ctx.args.outcome, ctx.args.note)
    ctx.out.result(run.as_dict(), f"Ended {run.id}: {run.outcome}.")


def _cmd_run_due(ctx: Context) -> None:
    layout, config = ctx.layout()
    is_due, why = Signals(layout, ctx.domain, config=config).due()
    ctx.code = 0 if is_due else 1
    ctx.out.result({"due": is_due, "why": why}, f"{'Due' if is_due else 'Not due'}: {why}.")


def _approval_line(a: Mapping[str, Any]) -> str:
    cap = f", at most {a['cap']}" if a["cap"] else ""
    return f"{a['name']}: {a['covers']} until {a['until']}{cap} ({a['status']}, used {a['uses']})"


def _cmd_approval_grant(ctx: Context) -> None:
    layout, config = ctx.layout()
    approval = Approvals(layout, ctx.domain, ctx.who(), config).grant(
        ctx.args.name,
        ctx.args.covers,
        ctx.args.until,
        cap=ctx.args.max,
        note=ctx.args.note,
        channel=_channel(ctx),
    )
    doc = approval.as_dict()
    ctx.out.result(doc, f"Granted {_approval_line(doc)}")


def _cmd_approval_revoke(ctx: Context) -> None:
    layout, config = ctx.layout()
    approval = Approvals(layout, ctx.domain, ctx.who(), config).revoke(
        ctx.args.name, ctx.args.note, channel=_channel(ctx)
    )
    ctx.out.result(approval.as_dict(), f"Revoked {approval.name}.")


def _cmd_approval_list(ctx: Context) -> None:
    layout, config = ctx.layout()
    found = [a.as_dict() for a in Approvals(layout, ctx.domain, config=config).all().values()]
    lines = [_approval_line(a) for a in found] or ["No standing approvals."]
    ctx.out.result({"approvals": found}, "\n".join(lines))


def _cmd_approval_use(ctx: Context) -> None:
    layout, config = ctx.layout()
    approval = Approvals(layout, ctx.domain, ctx.who(), config).use_action(
        ctx.args.action, item_id=ctx.args.item, note=ctx.args.note
    )
    ctx.out.result(
        {"action": ctx.args.action, "approval": approval.name, "item": ctx.args.item},
        f"Go ahead: {ctx.args.action} is covered by {approval.name}.",
    )


def _cmd_signal_post(ctx: Context) -> None:
    layout, config = ctx.layout()
    data = Signals(layout, ctx.domain, ctx.who(), config).post(
        ctx.args.source, ctx.args.kind, ctx.args.summary, ctx.args.ref
    )
    if "item" in data:
        then = f"opened {data['item']}"
    elif "duplicate_of" in data:
        then = f"already open as {data['duplicate_of']}"
    elif "escalation" in data:
        then = f"escalated as {data['escalation']}"
    else:
        then = "a run is now due"
    ctx.out.result(data, f"Signal {data['source']} {data['kind']}: {then}.")


def _cmd_inbox(ctx: Context) -> None:
    layout, config = ctx.layout()
    gates = Gates(layout, ctx.domain, config=config)
    open_gates = [g for g in gates.all().values() if g.is_open]
    waiting = Escalations(layout, ctx.domain, config=config).open_ones()
    titles = _titles(ctx, gates)
    lines = [f"Gates to rule ({len(open_gates)}):"] if open_gates else ["No gates to rule."]
    lines += [f"  {_gate_line(g, titles)}" for g in open_gates]
    lines += [f"Escalations ({len(waiting)}):"] if waiting else ["No escalations."]
    lines += [f"  {e.label()}" for e in waiting]
    ctx.out.result(
        {"gates": [g.as_dict() for g in open_gates], "escalations": [e.as_dict() for e in waiting]},
        "\n".join(lines),
    )


def _cmd_esc_raise(ctx: Context) -> None:
    layout, config = ctx.layout()
    esc = Escalations(layout, ctx.domain, ctx.who(), config).raise_(
        ctx.args.subject, ctx.args.reason, ctx.args.item
    )
    ctx.out.result(esc.as_dict(), f"Escalated {esc.label()}")


def _cmd_esc_resolve(ctx: Context) -> None:
    layout, config = ctx.layout()
    esc = Escalations(layout, ctx.domain, ctx.who(), config).resolve(
        ctx.args.escalation, ctx.args.note
    )
    ctx.out.result(esc.as_dict(), f"Resolved {esc.id}: {esc.note}")


def _cmd_budget_report(ctx: Context) -> None:
    layout, config = ctx.layout()
    warning = Runs(layout, ctx.domain, ctx.who(), config).report_tokens(
        ctx.args.id, ctx.args.tokens
    )
    message = f"Recorded {ctx.args.tokens} tokens on {ctx.args.id}."
    ctx.out.result(
        {"item": ctx.args.id, "tokens": ctx.args.tokens, "warning": warning},
        f"{message} WARNING: {warning}" if warning else message,
    )


def _cmd_hook_identity(ctx: Context) -> None:
    # Hook output is Claude Code's format, not ours: print it as-is, or nothing.
    response = run_hook(ctx.domain, sys.stdin.read())
    if response:
        sys.stdout.write(response + "\n")


def _cmd_hook_lane(ctx: Context) -> None:
    response = run_hook(ctx.domain, sys.stdin.read(), lane_guard_hook)
    if response:
        sys.stdout.write(response + "\n")


def _hook_layout(ctx: Context, hook_input: Mapping[str, Any]) -> Layout | None:
    """The project a hook runs in, or ``None`` outside one. Never raises."""
    cwd = hook_input.get("cwd")
    try:
        return find_root(ctx.domain, start=Path(cwd) if isinstance(cwd, str) else None)
    except ForgeError:
        return None


def _read_hook_input() -> dict[str, Any]:
    try:
        doc = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return {}
    return doc if isinstance(doc, dict) else {}


def _cmd_hook_charter(ctx: Context) -> None:
    # Only inside the team's project, so a plugin enabled everywhere stays quiet elsewhere.
    hook_input = _read_hook_input()
    if _hook_layout(ctx, hook_input) is None:
        return
    event = hook_input.get("hook_event_name")
    out = {
        "hookEventName": event if event in ("SessionStart", "SubagentStart") else "SessionStart",
        "additionalContext": charter.text(ctx.domain),
    }
    sys.stdout.write(json.dumps({"hookSpecificOutput": out}) + "\n")


def _cmd_hook_notify(ctx: Context) -> None:
    # A notification hook must never get in the way of a session: on any
    # failure it prints nothing and exits 0.
    layout = _hook_layout(ctx, _read_hook_input())
    if layout is None:
        return
    try:
        config = load_config(layout, ctx.domain).data
        text = notify.for_claude_ui(ctx.domain, layout, config)
        notify.flush(ctx.domain, layout, config)
    except ForgeError:
        return
    if text:
        sys.stdout.write(json.dumps({"systemMessage": text}) + "\n")


def _cmd_hook_end(ctx: Context) -> None:
    hook_input = _read_hook_input()
    session = hook_input.get("session_id")
    layout = _hook_layout(ctx, hook_input)
    if layout is None or not isinstance(session, str):
        return
    try:
        end_session(layout, session)
    except (ForgeError, OSError):
        return


def _send_quietly(ctx: Context) -> None:
    """Send pending Slack notifications; a failure is one line on stderr, never an error."""
    try:
        layout, config = ctx.layout()
        result = notify.flush(ctx.domain, layout, config)
    except ForgeError:
        return
    if result["error"]:
        sys.stderr.write(f"{ctx.app.prog}: Slack not reached ({result['error']}); will retry\n")


def _cmd_notify_send(ctx: Context) -> None:
    layout, config = ctx.layout()
    result = notify.flush(ctx.domain, layout, config)
    if not result["configured"]:
        text = "Slack is not set up (notify.slack.webhook_env, and that variable set)."
    elif result["error"]:
        text = f"Slack not reached: {result['error']}. Nothing was marked sent."
    else:
        text = f"Sent {result['sent']}" + (
            f"; {result['held']} held for quiet hours." if result["held"] else "."
        )
    ctx.out.result(result, text)
    if result["error"]:
        ctx.code = int(ExitCode.DATA)


def _cmd_notify_test(ctx: Context) -> None:
    _layout, config = ctx.layout()
    notify.send_test(ctx.domain, config)
    ctx.out.result({"sent": True}, "Slack answered: the test message was sent.")
