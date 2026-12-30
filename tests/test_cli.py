# SPDX-License-Identifier: Apache-2.0
"""The shared command line, driven through a test team's App."""

from __future__ import annotations

import argparse
import io
import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from teaimforge.cli import NO_IDENTITY, App, Command, Context, describe_plan
from teaimforge.domain import Domain
from teaimforge.errors import ExitCode, ForgeError
from teaimforge.events import EventStore
from teaimforge.identity import Identity
from teaimforge.items import Items
from teaimforge.migrate import Plan
from teaimforge.output import Output
from teaimforge.paths import Layout


def _new_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("--priority", choices=("high", "normal", "low"), default="normal")
    p.add_argument("--owner")


def _new_fields(args: argparse.Namespace, _: Items, __: Identity) -> dict[str, Any]:
    return {"priority": args.priority, "owner": args.owner}


def make_app(domain: Domain, **extra: Any) -> App:
    return App(
        domain,
        version="1.2.3",
        description="Testforge: a test team.",
        new_options=_new_options,
        new_fields=_new_fields,
        list_filters=("owner",),
        show_fields=("priority", "owner"),
        **extra,
    )


@pytest.fixture
def app(domain: Domain) -> App:
    return make_app(domain)


@pytest.fixture
def project(
    tmp_path: Path, app: App, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Path:
    assert app.main(["--quiet", "init", "--root", str(tmp_path), "--project", "demo"]) == 0
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TESTFORGE_ROLE", "operator")
    monkeypatch.delenv("TESTFORGE_SESSION", raising=False)
    capsys.readouterr()
    return tmp_path


def run(app: App, capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, Any]:
    code = app.main(["--json", *argv])
    out, _ = capsys.readouterr()
    return code, json.loads(out)


def text(app: App, capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = app.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def as_role(monkeypatch: pytest.MonkeyPatch, role: str) -> None:
    monkeypatch.setenv("TESTFORGE_ROLE", role)


# ------------------------------------------------------------------ parser


def test_every_core_command_is_registered(app: App) -> None:
    assert app.command_names() == [
        "init",
        "new",
        "move",
        "rename",
        "assign",
        "show",
        "list",
        "ledger",
        "reindex",
        "archive",
        "verify",
        "migrate",
        "backup",
        "restore",
        "gate open",
        "gate rule",
        "gate list",
        "finding add",
        "finding resolve",
        "msg send",
        "msg state",
        "insight add",
        "autonomy show",
        "autonomy set",
        "go",
        "run start",
        "run status",
        "run end",
        "run due",
        "approval grant",
        "approval revoke",
        "approval list",
        "approval use",
        "signal post",
        "inbox",
        "escalation raise",
        "escalation resolve",
        "budget report",
        "hook identity",
        "hook lane-guard",
        "hook charter",
        "hook notify",
        "hook session-end",
        "notify send",
        "notify test",
    ]
    assert set(app.handlers) == set(app.command_names())
    assert app.prog == "testforge"


def test_help_and_version(app: App, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        app.main(["--help"])
    out, _ = capsys.readouterr()
    assert out.startswith("usage: testforge")
    assert "Testforge: a test team." in out
    assert "  gate rule\n" in out
    with pytest.raises(SystemExit):
        app.main(["--version"])
    assert capsys.readouterr().out == "testforge 1.2.3\n"


def test_options_come_from_the_domain(app: App) -> None:
    parser = app.build_parser()
    args = parser.parse_args(["gate", "rule", "WID-0001:G2:1", "revise", "--target", "spec"])
    assert args.target == "spec"
    args = parser.parse_args(["list", "--owner", "ann", "--type", "gizmo"])
    assert (args.where_owner, args.type) == ("ann", "gizmo")
    with pytest.raises(ForgeError) as err:
        parser.parse_args(["new", "sprocket", "x"])
    assert err.value.reason == "usage"


def test_usage_errors_are_json_when_asked(app: App, capsys: pytest.CaptureFixture[str]) -> None:
    code, doc = run(app, capsys, "frobnicate")
    assert (code, doc["error"]["reason"]) == (1, "usage")
    code, _, err = text(app, capsys, "frobnicate")
    assert code == 1
    assert err.startswith("testforge: argument COMMAND: invalid choice")


def test_list_filters_must_be_item_fields(domain: Domain) -> None:
    with pytest.raises(ValueError, match="list_filters: not item fields: colour"):
        App(domain, version="1", description="x", list_filters=("colour",))


def test_a_team_adds_and_replaces_commands(
    domain: Domain, capsys: pytest.CaptureFixture[str]
) -> None:
    def hello(ctx: Context) -> None:
        ctx.out.result({"name": ctx.args.name}, f"Hello, {ctx.args.name}")

    def build(p: argparse.ArgumentParser) -> None:
        p.add_argument("name")

    def quiet_verify(ctx: Context) -> None:
        ctx.out.result({}, "replaced")

    app = make_app(
        domain,
        commands=(
            Command("greet hello", "say hello", hello, build, "greetings", writes=False),
            Command("verify", "replaced", quiet_verify, writes=False),
        ),
    )
    assert text(app, capsys, "greet", "hello", "Ann")[1] == "Hello, Ann\n"
    assert text(app, capsys, "verify")[1] == "replaced\n"


def test_needs_identity(app: App) -> None:
    parser = app.build_parser()
    for line, needed in [
        (["list"], False),
        (["gate", "list"], False),
        (["ledger", "--check"], False),
        (["ledger"], True),
        (["migrate", "--check"], False),
        (["new", "widget", "x"], True),
    ]:
        assert app.needs_identity(parser.parse_args(line)) is needed
    assert "verify" in NO_IDENTITY


def test_writing_commands_need_a_role(
    project: Path, app: App, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("TESTFORGE_ROLE")
    code, doc = run(app, capsys, "new", "widget", "x")
    assert (code, doc["error"]["reason"]) == (2, "missing_identity")
    assert run(app, capsys, "list")[0] == 0


def test_a_missing_handler_and_an_unexpected_error(
    app: App, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    del app.handlers["verify"]
    code, doc = run(app, capsys, "verify")
    assert (code, doc["error"]["reason"]) == (10, "not_implemented")

    def boom(*_: object) -> None:
        raise RuntimeError("kaboom")

    monkeypatch.setattr(app, "run", boom)
    monkeypatch.delenv("TESTFORGE_DEBUG", raising=False)
    code, _, err = text(app, capsys, "list")
    assert (code, err) == (10, "testforge: RuntimeError: kaboom [internal_error]\n")
    monkeypatch.setenv("TESTFORGE_DEBUG", "1")
    with pytest.raises(RuntimeError):
        app.main(["list"])


def test_emit_uses_the_pinned_identity(app: App, layout: Layout) -> None:
    args = app.build_parser().parse_args(["verify"])
    ctx = Context(app, args, Output(), Identity("developer", "s-1"))
    event = ctx.emit(EventStore(layout, app.domain), "widget_made", {"actor": "operator"})
    assert (event["actor"], event["session"]) == ("developer", "s-1")
    with pytest.raises(ForgeError) as err:
        Context(app, args, Output()).emit(EventStore(layout, app.domain), "widget_made")
    assert err.value.code == ExitCode.INTERNAL


# ----------------------------------------------------------------- commands


def test_init_and_verify(tmp_path: Path, app: App, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = text(app, capsys, "init", "--root", str(tmp_path))
    assert code == 0
    assert out.startswith(f"Initialized .testforge/ in {tmp_path}. It is private")
    code, doc = run(app, capsys, "verify", "--root", str(tmp_path))
    assert doc == {"ok": True, "events": 0}
    (tmp_path / ".testforge" / "events.jsonl").write_text('{"v": 1}\n')
    code, doc = run(app, capsys, "verify", "--root", str(tmp_path))
    assert (code, doc["error"]["reason"]) == (5, "chain_broken")


def test_init_without_git(
    tmp_path: Path, app: App, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("shutil.which", lambda name: None)
    assert "WARNING: git was not found" in text(app, capsys, "init", "--root", str(tmp_path))[1]


def test_an_item_through_its_life(
    project: Path, app: App, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    as_role(monkeypatch, "orchestrator")
    out = text(app, capsys, "new", "widget", "Login form", "--owner", "ann")[1]
    assert out == "Created WID-0001 — Login form — .testforge/active/WID-0001/spec.md\n"
    assert text(app, capsys, "new", "widget", "Other")[0] == 0
    assert text(app, capsys, "rename", "WID-0001", "Login form")[1] == (
        "Unchanged: WID-0001 — Login form\n"
    )
    assert text(app, capsys, "rename", "WID-0001", "Sign-in")[1] == (
        "Renamed WID-0001 — Sign-in (was: Login form)\n"
    )
    assert text(app, capsys, "assign", "WID-0001", "developer")[1] == (
        "Assigned WID-0001 — Sign-in to developer\n"
    )
    assert text(app, capsys, "move", "WID-0001", "BUILD")[1] == (
        "Moved WID-0001 — Sign-in: INTAKE → BUILD\n"
    )
    found = run(app, capsys, "list", "--owner", "ann")[1]["items"]
    assert [i["id"] for i in found] == ["WID-0001"]
    assert text(app, capsys, "list", "--state", "DONE")[1] == "No items.\n"
    assert text(app, capsys, "list", "--open")[1].splitlines() == [
        "WID-0001 — Sign-in — BUILD — widget",
        "WID-0002 — Other — INTAKE — widget",
    ]
    shown = text(app, capsys, "show", "WID-0001")[1].splitlines()
    assert shown[0] == "WID-0001 — Sign-in — .testforge/active/WID-0001/spec.md"
    assert shown[1] == ("  widget · BUILD · priority normal · owner ann · assigned developer")
    assert shown[2] == "History:"


def test_gates_findings_insights_and_show(
    project: Path, app: App, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    as_role(monkeypatch, "orchestrator")
    run(app, capsys, "new", "widget", "W")
    assert text(app, capsys, "gate", "open", "PEER", "WID-0001", "--summary", "Look")[1] == (
        "Opened WID-0001:PEER:1 — Look — on WID-0001 — W — open\n"
    )
    assert text(app, capsys, "gate", "open", "BUDGET", "--summary", "Spend")[0] == 0
    assert text(app, capsys, "gate", "list", "--open")[1].splitlines()[1] == (
        "BUDGET:1 — Spend — open (desk-only)"
    )
    as_role(monkeypatch, "operator")
    monkeypatch.setenv("TESTFORGE_SESSION", "tui")
    assert text(app, capsys, "gate", "rule", "WID-0001:PEER:1", "accept")[0] == 0
    last = list(EventStore(Layout.at(project, app.domain), app.domain).events())[-1]
    assert last["data"]["channel"] == "tui"
    assert text(app, capsys, "gate", "list", "--item", "WID-0001")[1].startswith(
        "WID-0001:PEER:1 — Look"
    )
    assert text(app, capsys, "gate", "list", "--item", "WID-0009")[1] == "No gates.\n"
    as_role(monkeypatch, "developer")
    assert text(app, capsys, "finding", "add", "WID-0001", "Typo", "--severity", "low")[1] == (
        "Raised WID-0001:F1 — low — Typo\n"
    )
    out = text(app, capsys, "finding", "add", "WID-0001", "X", "--severity", "low", "--at", "a:1")
    assert out[1].endswith(" at a:1\n")
    assert text(app, capsys, "finding", "resolve", "WID-0001:F1", "--how", "fixed")[1].startswith(
        "Resolved WID-0001:F1 — Typo — fixed"
    )
    assert text(app, capsys, "insight", "add", "Check spelling", "--from", "WID-0001")[1] == (
        "Recorded INSIGHT-0001 — Check spelling\n"
    )
    run(app, capsys, "insight", "add", "Plain")
    as_role(monkeypatch, "orchestrator")
    run(app, capsys, "insight", "add", "Tagged", "--tag", "ui")
    assert text(app, capsys, "show", "INSIGHT-0001")[1] == (
        "INSIGHT-0001 — Check spelling — from WID-0001\n"
    )
    assert text(app, capsys, "show", "INSIGHT-0003")[1] == "INSIGHT-0003 — Tagged [ui]\n"
    assert run(app, capsys, "show", "INSIGHT-0009")[1]["error"]["reason"] == "insight_not_found"
    sections = [line for line in text(app, capsys, "show", "WID-0001")[1].splitlines()]
    assert {"Gates:", "Findings:", "Insights:"} <= set(sections)


def test_messages(
    project: Path, app: App, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    as_role(monkeypatch, "orchestrator")
    argv = ("msg", "send", "Why?", "--from", "developer", "--to", "verifier", "--kind", "question")
    out = text(app, capsys, *argv)[1]
    assert out.startswith("Relayed msg_")
    assert out.endswith(" — developer → verifier — question — relayed\n")
    msg = out.split()[1]
    assert text(app, capsys, "msg", "state", msg, "delivered")[1].endswith("delivered\n")
    as_role(monkeypatch, "verifier")
    out = text(app, capsys, "msg", "state", msg, "snoozed", "--until", "2099-01-01T09:00Z")[1]
    assert out.endswith("snoozed until 2099-01-01T09:00:00Z\n")


def test_archive_ledger_and_reindex(
    project: Path, app: App, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    as_role(monkeypatch, "orchestrator")
    run(app, capsys, "new", "widget", "Old")
    run(app, capsys, "move", "WID-0001", "ABANDONED", "--note", "no")
    code, doc = run(app, capsys, "ledger", "--check")
    assert (code, doc["error"]["reason"]) == (2, "ledger_stale")
    assert text(app, capsys, "ledger")[1].startswith("Wrote ")
    assert text(app, capsys, "ledger")[1].startswith("Already current: ")
    assert text(app, capsys, "ledger", "--check")[1].startswith("Current: ")
    out = text(app, capsys, "archive", "WID-0001")[1]
    assert out == (
        "Archived WID-0001 — Old (ABANDONED) → .testforge/archive/WID-0001.md; "
        "1 file rolled up, .testforge/active/WID-0001 removed\n"
    )
    assert text(app, capsys, "reindex")[1] == "Rebuilt the index: 1 items.\n"
    (project / ".testforge" / "archive" / "WID-0001.md").write_text("edited")
    code, doc = run(app, capsys, "reindex")
    assert (code, doc["error"]["reason"]) == (5, "archive_damaged")


def test_archive_finishes_an_interrupted_run(
    project: Path, app: App, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from teaimforge.archive import Archiver  # noqa: PLC0415

    as_role(monkeypatch, "orchestrator")
    run(app, capsys, "new", "widget", "Old")
    run(app, capsys, "move", "WID-0001", "ABANDONED", "--note", "no")
    with monkeypatch.context() as m:
        m.setattr(Archiver, "_remove", lambda self, removed: None)
        run(app, capsys, "archive", "WID-0001")
    assert text(app, capsys, "archive", "WID-0001")[1].startswith("Finished archiving WID-0001")


def test_reindex_reports_repairs(
    project: Path, app: App, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    as_role(monkeypatch, "orchestrator")
    run(app, capsys, "new", "widget", "A")
    run(app, capsys, "new", "widget", "B")
    spec = project / ".testforge" / "active" / "WID-0001" / "spec.md"
    spec.write_text(spec.read_text().replace('state: "INTAKE"', 'state: "DONE"'))
    (project / ".testforge" / "active" / "WID-0002" / "spec.md").unlink()
    assert text(app, capsys, "reindex")[1].splitlines() == [
        "Rebuilt the index: 2 items.",
        "Front-matter corrected from the log: WID-0001",
        "Item files recreated from the log: WID-0002",
    ]


def test_migrate(project: Path, app: App, capsys: pytest.CaptureFixture[str]) -> None:
    assert text(app, capsys, "migrate", "--check")[1] == (
        "Nothing to migrate: every record is current\n"
    )
    assert text(app, capsys, "migrate")[1] == "Nothing to migrate: every record is current\n"


def test_describe_plan() -> None:
    plan = Plan(events=1, items=(("WID-0001", "a"), ("WID-0002", "b")), config=True)
    assert describe_plan(plan) == "1 event, 2 item files (WID-0001, WID-0002), config.yaml"
    assert describe_plan(Plan(events=2, items=(("WID-0001", "a"),))) == (
        "2 events, 1 item file (WID-0001)"
    )


def test_backup_and_restore_refusals(
    project: Path, app: App, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, doc = run(app, capsys, "backup", "--recipient", "age1x")
    assert (code, doc["error"]["reason"]) == (1, "no_backup_dir")
    code, doc = run(app, capsys, "backup", "--to", str(tmp_path / "nope"), "--recipient", "age1x")
    assert doc["error"]["reason"] == "backup_inside_project"
    code, doc = run(app, capsys, "restore", "a.age", "--identity", "k")
    assert (code, doc["error"]["reason"]) == (2, "already_initialized")


def test_hooks(
    project: Path, app: App, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hook = {
        "session_id": "s",
        "cwd": str(project),
        "tool_name": "Bash",
        "agent_type": "developer",
        "tool_input": {"command": "testforge list"},
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(hook)))
    out = text(app, capsys, "hook", "identity")[1]
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "allow"
    hook = {**hook, "tool_name": "Read", "tool_input": {"file_path": ".testforge/events.jsonl"}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(hook)))
    out = text(app, capsys, "hook", "lane-guard")[1]
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"
    quiet = {**hook, "tool_input": {"file_path": "README.md"}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(quiet)))
    assert text(app, capsys, "hook", "lane-guard")[1] == ""
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({**hook, "tool_name": "Glob"})))
    assert text(app, capsys, "hook", "identity")[1] == ""


def test_parents_on_the_command_line(
    domain: Domain, project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def boxed(p: argparse.ArgumentParser) -> None:
        p.add_argument("--box")

    app = App(
        domain,
        version="1",
        description="x",
        new_options=boxed,
        new_fields=lambda args, _, __: {"box": args.box},
    )
    run(app, capsys, "new", "gizmo", "Box")
    run(app, capsys, "new", "widget", "In it", "--box", "GIZ-0001")
    run(app, capsys, "new", "widget", "Loose")
    assert text(app, capsys, "list", "--parent", "GIZ-0001")[1] == (
        "WID-0001 — In it — INTAKE — widget\n"
    )
    shown = text(app, capsys, "show", "GIZ-0001")[1].splitlines()
    assert shown[-2:] == ["Children:", "  WID-0001 — In it — INTAKE"]
    code, doc = run(app, capsys, "new", "widget", "Bad", "--box", "WID-0002")
    assert (code, doc["error"]["reason"]) == (1, "parent_type")


# ------------------------------------------------------------------ autonomy and runs


def test_a_supervised_run_from_the_command_line(  # noqa: PLR0915 - one story, end to end
    project: Path, app: App, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run(app, capsys, "new", "widget", "Login")
    code, out, _ = text(app, capsys, "autonomy", "show")
    assert (code, out) == (0, "The project runs gated.\n")
    as_role(monkeypatch, "orchestrator")
    code, out, _ = text(app, capsys, "autonomy", "set", "supervised", "--note", "new project")
    assert out == "The project now runs supervised.\n"
    code, out, _ = text(app, capsys, "run", "start")
    assert code == 0
    assert out.startswith("Started run_")
    assert "  WID-0001 — Login — INTAKE → BUILD, PARKED, ABANDONED" in out
    assert out.endswith("Nothing is waiting on the operator.\n")
    as_role(monkeypatch, "developer")
    code, _, err = text(app, capsys, "move", "WID-0001", "BUILD")
    assert code == 2
    assert "needs the operator's go-ahead" in err
    code, out, _ = text(app, capsys, "run", "status")
    assert "Budget: " in out and "tool calls" in out
    assert "waiting on escalation esc_" in out
    assert "Waiting on the operator (1):" in out
    code, out, _ = text(app, capsys, "inbox")
    assert out.startswith("No gates to rule.\nEscalations (1):\n  esc_")
    code, out, _ = text(app, capsys, "budget", "report", "WID-0001", "--tokens", "500000")
    assert out.startswith("Recorded 500000 tokens on WID-0001. WARNING: WID-0001 has used")
    code, out, _ = text(
        app, capsys, "escalation", "raise", "dep:WID-0001", "--reason", "need a lib"
    )
    assert out.startswith("Escalated esc_")
    as_role(monkeypatch, "operator")
    code, out, _ = text(app, capsys, "go", "WID-0001", "--to", "BUILD", "--channel", "slack")
    assert out == "Go-ahead given: WID-0001 — Login may make its move to BUILD.\n"
    code, out, _ = text(app, capsys, "go", "WID-0001")
    assert out.endswith("may make its next move.\n")
    code, doc = run(app, capsys, "inbox")
    dep = next(e for e in doc["escalations"] if e["subject"] == "dep:WID-0001")
    code, out, _ = text(app, capsys, "escalation", "resolve", dep["id"], "--note", "approved")
    assert out == f"Resolved {dep['id']}: approved\n"
    as_role(monkeypatch, "developer")
    code, out, _ = text(app, capsys, "move", "WID-0001", "BUILD")
    assert code == 0
    as_role(monkeypatch, "orchestrator")
    code, out, _ = text(app, capsys, "autonomy", "set", "supervised", "--item", "WID-0001")
    assert out == "WID-0001 now runs supervised.\n"
    code, out, _ = text(app, capsys, "autonomy", "show", "--item", "WID-0001")
    assert out == "WID-0001 runs supervised.\n"
    as_role(monkeypatch, "operator")
    code, out, _ = text(app, capsys, "autonomy", "set", "gated")
    code, out, _ = text(app, capsys, "autonomy", "show")
    assert out == "The project runs gated.\nWID-0001 is held at supervised.\n"
    code, out, _ = text(app, capsys, "autonomy", "show", "--item", "WID-0001")
    assert out == "WID-0001 runs supervised (held below the project's gated).\n"
    code, out, _ = text(app, capsys, "run", "end", "done", "--note", "first pass")
    assert out.startswith("Ended run_") and out.endswith(": done.\n")
    code, out, _ = text(app, capsys, "run", "status")
    assert out.startswith("No run is open (gated).\n")
    code, out, _ = text(app, capsys, "inbox")
    assert out.startswith("No gates to rule.\nEscalations (1):")  # the token warning stays
    code, doc = run(app, capsys, "run", "start")
    assert doc["parked"] == []
    code, out, _ = text(app, capsys, "run", "start", "--replace")
    assert out.startswith("Started run_")


def test_runs_with_nothing_open(
    project: Path, app: App, capsys: pytest.CaptureFixture[str]
) -> None:
    _, out, _ = text(app, capsys, "run", "status")
    assert out == (
        "No run is open (gated).\nOpen items:\n  No open items.\n"
        "Nothing is waiting on the operator.\n"
    )
    _, out, _ = text(app, capsys, "inbox")
    assert out == "No gates to rule.\nNo escalations.\n"
    run(app, capsys, "new", "widget", "W")
    run(app, capsys, "gate", "open", "G2", "WID-0001", "--summary", "Ship?")
    _, out, _ = text(app, capsys, "inbox")
    assert out.startswith("Gates to rule (1):\n  WID-0001:G2:1")


# ------------------------------------------------------------------ approvals and signals


def test_approvals_and_signals_from_the_command_line(
    project: Path, app: App, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = project / ".testforge" / "config.yaml"
    config.write_text(
        config.read_text(encoding="utf-8")
        + "signals:\n  nightly-ci:\n    build_failed: {becomes: item, type: widget}\n"
        + "    flaky: {becomes: wake}\n  advisories:\n    cve: {becomes: escalate}\n",
        encoding="utf-8",
    )
    soon = (date.today() + timedelta(days=30)).isoformat()
    _, out, _ = text(app, capsys, "approval", "list")
    assert out == "No standing approvals.\n"
    code, out, _ = text(
        app,
        capsys,
        "approval",
        "grant",
        "peer-ok",
        "--covers",
        "gate:PEER=accept",
        "--until",
        soon,
        "--max",
        "3/day",
    )
    assert (
        out == f"Granted peer-ok: gate:PEER=accept until {soon}, at most 3/day (active, used 0)\n"
    )
    run(app, capsys, "autonomy", "set", "unattended")
    code, out, _ = text(app, capsys, "run", "due")
    assert (code, out) == (1, "Not due: no signals waiting and no schedule set.\n")
    as_role(monkeypatch, "intake")
    code, out, _ = text(
        app,
        capsys,
        "signal",
        "post",
        "nightly-ci",
        "build_failed",
        "--summary",
        "main is red",
        "--ref",
        "https://ci/1",
    )
    assert out == "Signal nightly-ci build_failed: opened WID-0001.\n"
    _, out, _ = text(
        app,
        capsys,
        "signal",
        "post",
        "nightly-ci",
        "build_failed",
        "--summary",
        "still red",
        "--ref",
        "https://ci/1",
    )
    assert out == "Signal nightly-ci build_failed: already open as WID-0001.\n"
    _, out, _ = text(app, capsys, "signal", "post", "advisories", "cve", "--summary", "CVE")
    assert out.startswith("Signal advisories cve: escalated as esc_")
    _, out, _ = text(app, capsys, "signal", "post", "nightly-ci", "flaky", "--summary", "flaky")
    assert out == "Signal nightly-ci flaky: a run is now due.\n"
    code, _, err = text(app, capsys, "new", "widget", "Sneaky")
    assert code == 2 and "intake role only posts signals" in err
    code, out, _ = text(app, capsys, "run", "due")
    assert (code, out) == (0, "Due: 4 signal(s) waiting, the last nightly-ci flaky.\n")
    as_role(monkeypatch, "orchestrator")
    run(app, capsys, "gate", "open", "PEER", "WID-0001", "--summary", "Small fix")
    code, out, _ = text(
        app, capsys, "gate", "rule", "WID-0001:PEER:1", "accept", "--under", "peer-ok"
    )
    assert code == 0 and out.startswith("Ruled WID-0001:PEER:1")
    code, _, err = text(app, capsys, "approval", "use", "restart-vm")
    assert code == 1 and "none declared" in err
    run(app, capsys, "run", "start")
    code, out, _ = text(app, capsys, "run", "due")
    assert code == 1 and out.startswith("Not due: run run_")
    as_role(monkeypatch, "operator")
    _, out, _ = text(app, capsys, "approval", "list")
    assert "(active, used 1)" in out
    _, out, _ = text(app, capsys, "approval", "revoke", "peer-ok", "--note", "done")
    assert out == "Revoked peer-ok.\n"


def test_using_a_declared_action(
    tmp_path: Path,
    domain: Domain,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    labs = make_app(replace(domain, actions=("restart-vm",)))
    assert labs.main(["--quiet", "init", "--root", str(tmp_path), "--project", "lab"]) == 0
    monkeypatch.chdir(tmp_path)
    as_role(monkeypatch, "operator")
    soon = (date.today() + timedelta(days=30)).isoformat()
    labs.main(["--quiet", "autonomy", "set", "delegated"])
    labs.main(
        ["--quiet", "approval", "grant", "vms", "--covers", "action:restart-vm", "--until", soon]
    )
    capsys.readouterr()
    as_role(monkeypatch, "orchestrator")
    code, out, _ = text(labs, capsys, "approval", "use", "restart-vm", "--note", "vm3 hung")
    assert (code, out) == (0, "Go ahead: restart-vm is covered by vms.\n")
