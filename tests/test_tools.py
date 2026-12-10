# SPDX-License-Identifier: Apache-2.0
"""A team's commands as MCP tools, and the server that offers them."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import anyio
import pytest

from teaimforge import tools
from teaimforge.cli import App
from teaimforge.domain import Domain
from teaimforge.errors import ForgeError
from teaimforge.events import EventStore
from teaimforge.mcp_identity import sign_call
from teaimforge.mcp_server import build
from teaimforge.paths import Layout

SERVER = "core"


@pytest.fixture
def app(domain: Domain) -> App:
    return App(domain, version="9.9.9", description="t")


@pytest.fixture
def project(tmp_path: Path, app: App, capsys: pytest.CaptureFixture[str]) -> Layout:
    assert app.main(["--quiet", "init", "--root", str(tmp_path), "--project", "p"]) == 0
    capsys.readouterr()
    return Layout.at(tmp_path, app.domain)


def signed(layout: Layout, app: App, name: str, args: dict[str, Any], role: str) -> dict[str, Any]:
    full = tools.full_names(app, SERVER, name)[0]
    return sign_call(layout, role, "sess1", full, args, f"call_{name}_{len(args)}")


def by_name(app: App) -> dict[str, tools.ToolSpec]:
    return {s.name: s for s in tools.specs(app)}


# ------------------------------------------------------------------ schemas


def test_every_offered_command_is_a_tool(app: App) -> None:
    names = by_name(app)
    assert "gate_rule" in names and "msg_send" in names and "run_start" in names
    assert not {"init", "backup", "restore", "migrate", "hook_identity", "notify_test"} & set(names)
    assert names["gate_list"].writes is False and names["gate_open"].writes is True
    assert "show" not in {s.name for s in tools.specs(app, exclude=("show",))}


def test_schemas_follow_the_arguments(app: App) -> None:
    gate_open = by_name(app)["gate_open"].schema
    assert gate_open["required"] == ["kind", "summary"]
    assert gate_open["additionalProperties"] is False
    assert gate_open["properties"][tools.FIELD]["type"] == "object"
    props = gate_open["properties"]
    assert props["kind"]["enum"] == [k.name for k in app.domain.gate_kinds]
    assert props["option"] == {
        "type": "array", "items": {"type": "string"}, "description": "an answer offered",
    }  # fmt: skip
    budget = by_name(app)["budget_report"].schema["properties"]
    assert budget["tokens"]["type"] == "integer"
    flags = [p for s in tools.specs(app) for p in s.schema["properties"].values()]
    assert any(p["type"] == "boolean" for p in flags)


def test_arguments_become_command_words(app: App) -> None:
    command = app.commands["gate open"]
    parser = tools._parser(app, command)
    assert tools.argv_for(parser, {"kind": "PEER", "summary": "-odd", "option": ["a", "b"]}) == [
        "--summary=-odd", "--option=a", "--option=b", "--", "PEER",
    ]  # fmt: skip
    for bad in ({"nope": 1}, {"kind": True}, {"kind": ["PEER"]}, {"option": "a"}):
        with pytest.raises(ForgeError):
            tools.argv_for(parser, bad)


def test_flags_and_lists(app: App) -> None:
    for spec in tools.specs(app):
        parser = tools._parser(app, app.commands[spec.command])
        for dest, prop in spec.schema["properties"].items():
            if prop["type"] == "boolean" and dest != tools.FIELD:
                words = tools.argv_for(parser, {dest: True})
                assert words and words[0].startswith("--")
                with pytest.raises(ForgeError):
                    tools.argv_for(parser, {dest: "yes"})


# ------------------------------------------------------------------ calls


def test_reads_need_no_identity(app: App, project: Layout) -> None:
    ok, doc = tools.call(app, project, SERVER, "gate_list", {})
    assert ok and "gates" in doc


def test_writes_need_a_signed_identity(app: App, project: Layout) -> None:
    args = {"kind": "BUDGET", "summary": "more tokens?"}
    ok, doc = tools.call(app, project, SERVER, "gate_open", args)
    assert not ok and doc["error"]["reason"] == "identity_missing"
    assert any(e["type"] == "identity_rejected" for e in EventStore(project, app.domain).events())

    ok, doc = tools.call(
        app, project, SERVER, "gate_open", signed(project, app, "gate_open", args, "orchestrator")
    )
    assert ok, doc
    opened = [e for e in EventStore(project, app.domain).events() if e["type"] == "gate_opened"]
    assert opened[-1]["actor"] == "orchestrator" and opened[-1]["session"] == "sess1"


def test_a_signature_is_for_one_tool(app: App, project: Layout) -> None:
    args = {"kind": "BUDGET", "summary": "more tokens?"}
    forged = signed(project, app, "msg_send", args, "orchestrator")
    ok, doc = tools.call(app, project, SERVER, "gate_open", forged)
    assert not ok and doc["error"]["reason"] == "identity_invalid"


def test_bad_calls_are_error_results(app: App, project: Layout) -> None:
    ok, doc = tools.call(app, project, SERVER, "init", {})
    assert not ok and doc["error"]["reason"] == "unknown_tool"
    ok, doc = tools.call(app, project, SERVER, "gate_list", {"bogus": 1})
    assert not ok and doc["error"]["reason"] == "invalid_argument"
    ok, doc = tools.call(app, project, SERVER, "show", {"id": "WID-9999"})
    assert not ok and doc["error"]["code"] != 0


# ------------------------------------------------------------------ the server


def test_the_server_lists_and_calls(
    app: App, project: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(project.root)
    server = build(app, SERVER)

    class Params:
        name = "gate_list"
        arguments: dict[str, Any] | None = None

    async def go() -> tuple[Any, Any]:
        listed = await server.get_request_handler("tools/list").handler(None, None)
        called = await server.get_request_handler("tools/call").handler(None, Params())
        return listed, called

    listed, called = anyio.run(go)
    names = {t.name: t for t in listed.tools}
    assert names["gate_list"].annotations.read_only_hint is True
    assert names["gate_open"].annotations.read_only_hint is False
    assert called.is_error is False
    assert json.loads(called.content[0].text) == called.structured_content
