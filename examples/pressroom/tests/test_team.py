# SPDX-License-Identifier: Apache-2.0
"""Press Room works end to end, and its safeguards hold: only the writer writes
posts, only the researcher writes sources, the editor writes neither, and
publishing is the operator's decision alone."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from teaimforge.paths import Layout
from teaimforge.tools import specs
from teaimforge.walls import path_denial

from pressroom.cli import APP, main
from pressroom.domain import DOMAIN

ROOT = Path(__file__).resolve().parents[1]
HOOKS = ("identity", "lane-guard", "charter", "notify", "session-end")


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> Any:
    assert main(["--json", *argv]) == 0, capsys.readouterr()
    return json.loads(capsys.readouterr().out)


def refused(capsys: pytest.CaptureFixture[str], *argv: str) -> str:
    assert main(["--json", *argv]) == 2
    reason: str = json.loads(capsys.readouterr().out)["error"]["reason"]
    return reason


@pytest.fixture
def project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Path:
    assert main(["--quiet", "init", "--root", str(tmp_path), "--project", "demo"]) == 0
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(DOMAIN.env("ROLE"), "operator")
    monkeypatch.delenv(DOMAIN.env("SESSION"), raising=False)
    capsys.readouterr()
    return tmp_path


def as_role(monkeypatch: pytest.MonkeyPatch, role: str) -> None:
    monkeypatch.setenv(DOMAIN.env("ROLE"), role)


def to_edit(capsys: pytest.CaptureFixture[str]) -> str:
    post = run(capsys, "new", "post", "Why the bridge closed")["id"]
    run(capsys, "move", post, "DRAFT")
    run(capsys, "move", post, "EDIT")
    return str(post)


def test_a_post_is_published_once_the_operator_accepts(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    post = to_edit(capsys)
    assert refused(capsys, "move", post, "PUBLISHED")  # no ruling yet
    gate = run(capsys, "gate", "open", "PUBLISH", post, "--summary", "Ready")["id"]
    run(capsys, "gate", "rule", gate, "accept")
    assert run(capsys, "move", post, "PUBLISHED")["state"] == "PUBLISHED"


def test_revise_sends_the_post_back_to_the_writer(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    post = to_edit(capsys)
    gate = run(capsys, "gate", "open", "PUBLISH", post, "--summary", "Ready")["id"]
    run(capsys, "gate", "rule", gate, "revise", "--note", "the second claim has no source")
    assert run(capsys, "move", post, "DRAFT")["state"] == "DRAFT"


def test_publishing_is_never_the_editor_s_decision(
    project: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    post = to_edit(capsys)
    as_role(monkeypatch, "editor")
    gate = run(capsys, "gate", "open", "PUBLISH", post, "--summary", "Ready")["id"]
    assert refused(capsys, "gate", "rule", gate, "accept")


@pytest.mark.parametrize(
    ("role", "path", "wall"),
    [
        ("researcher", "posts/POST-0001.md", "drafts"),
        ("editor", "posts/POST-0001.md", "drafts"),
        ("writer", "research/POST-0001/source.md", "sources"),
        ("editor", "research/POST-0001/source.md", "sources"),
    ],
)
def test_no_one_changes_another_role_s_work(project: Path, role: str, path: str, wall: str) -> None:
    layout = Layout.at(project, DOMAIN)
    denial = path_denial(DOMAIN, layout, role, action="write", path=project / path)
    assert denial is not None
    assert denial.wall.name == wall


@pytest.mark.parametrize(
    ("role", "path"),
    [("writer", "posts/POST-0001.md"), ("researcher", "research/POST-0001/source.md")],
)
def test_each_role_writes_its_own_work(project: Path, role: str, path: str) -> None:
    layout = Layout.at(project, DOMAIN)
    assert path_denial(DOMAIN, layout, role, action="write", path=project / path) is None


def test_the_researcher_answers_only_the_writer(
    project: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Roles never message each other directly; the orchestrator relays, and the
    # team's message rules decide which pairs may talk.
    as_role(monkeypatch, "orchestrator")
    args = ("msg", "send", "--from", "researcher", "--kind", "answer", "It was in the minutes.")
    run(capsys, *args[:2], "--to", "writer", *args[2:])
    assert refused(capsys, *args[:2], "--to", "editor", *args[2:]) == "pair_denied"


def test_agents_are_told_the_team_s_rule() -> None:
    assert any("research/" in rule for rule in DOMAIN.rules)


def test_the_commands_are_tools() -> None:
    names = {spec.name for spec in specs(APP)}
    assert {"new", "move", "gate_open", "gate_rule", "msg_send"} <= names


def test_every_role_has_an_agent() -> None:
    agents = {path.stem for path in (ROOT / "agents").glob("*.md")}
    assert set(DOMAIN.roles) == agents


#: What Claude Code accepts in an agent's ``model:`` (or a full model ID, ``claude-...``).
MODEL_ALIASES = ("inherit", "sonnet", "opus", "haiku", "fable")


def test_each_role_names_its_model_in_its_agent_file() -> None:
    # The agent file is the one place a role's model is chosen; ``inherit`` uses
    # the main session's model.
    for path in (ROOT / "agents").glob("*.md"):
        front = path.read_text(encoding="utf-8").split("---")[1]
        models = [
            line.split(":", 1)[1].strip()
            for line in front.splitlines()
            if line.startswith("model:")
        ]
        assert len(models) == 1, path.name
        assert models[0] in MODEL_ALIASES or models[0].startswith("claude-"), path.name


def test_the_plugin_runs_this_team() -> None:
    plugin = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text())
    assert plugin["name"] == DOMAIN.name
    hooks = json.loads((ROOT / "hooks" / "hooks.json").read_text())["hooks"]
    commands = {
        h["command"] for groups in hooks.values() for group in groups for h in group["hooks"]
    }
    assert commands == {f"{DOMAIN.name} hook {hook}" for hook in HOOKS}
    servers = json.loads((ROOT / ".mcp.json").read_text())["mcpServers"]
    assert servers == {DOMAIN.name: {"command": f"{DOMAIN.name}-mcp"}}
