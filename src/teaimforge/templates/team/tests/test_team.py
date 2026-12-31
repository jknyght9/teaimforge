# SPDX-License-Identifier: Apache-2.0
"""The team works end to end, and the plugin's files match the team."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from teaimforge.tools import specs

from __TEAM__.cli import APP, main
from __TEAM__.domain import DOMAIN

ROOT = Path(__file__).resolve().parents[1]
HOOKS = ("identity", "lane-guard", "charter", "notify", "session-end")


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> Any:
    assert main(["--json", *argv]) == 0, capsys.readouterr()
    return json.loads(capsys.readouterr().out)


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


def test_a_task_goes_from_new_to_done(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    task = run(capsys, "new", "task", "Write the first thing")["id"]
    run(capsys, "move", task, "WORK")
    run(capsys, "move", task, "REVIEW")
    gate = run(capsys, "gate", "open", "REVIEW", task, "--summary", "Ready")["id"]
    run(capsys, "gate", "rule", gate, "accept")
    assert run(capsys, "move", task, "DONE")["state"] == "DONE"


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
