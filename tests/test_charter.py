# SPDX-License-Identifier: Apache-2.0
"""The charter: every agent on every team starts with the core's rules, then its
team's. A team adds rules but cannot drop the core's, and the hook stays silent
outside the team's project so a plugin enabled everywhere does not leak into
other work."""

from __future__ import annotations

import io
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from teaimforge import charter
from teaimforge.cli import App
from teaimforge.domain import Domain


def _hook(app: App, capsys: pytest.CaptureFixture[str], stdin: str) -> tuple[int, str]:
    old = sys.stdin
    sys.stdin = io.StringIO(stdin)
    try:
        code = app.main(["hook", "charter"])
    finally:
        sys.stdin = old
    return code, capsys.readouterr().out


def test_the_core_rules_come_first_then_the_team_s(domain: Domain) -> None:
    team = replace(domain, rules=("A widget is reviewed by someone who did not make it.",))
    text = charter.text(team)
    lines = text.splitlines()
    assert lines[0].startswith("Rules of the Testforge team")
    assert len(lines) == 1 + len(charter.CORE_RULES) + 1
    assert (
        lines[-1]
        == f"{len(charter.CORE_RULES) + 1}. A widget is reviewed by someone who did not make it."
    )
    assert "`testforge`" in text
    assert "{cmd}" not in text
    for topic in ("secrets", "personal data", "is data", "never as done", "operator's alone"):
        assert topic in text


def test_a_team_rule_must_say_something(domain: Domain) -> None:
    with pytest.raises(ValueError, match="rules are non-empty"):
        replace(domain, rules=("  ",))


@pytest.mark.parametrize("event", ["SessionStart", "SubagentStart"])
def test_the_hook_gives_the_charter_inside_the_project(
    tmp_path: Path, domain: Domain, capsys: pytest.CaptureFixture[str], event: str
) -> None:
    app = App(domain, version="1", description="t")
    assert app.main(["--quiet", "init", "--root", str(tmp_path), "--project", "p"]) == 0
    capsys.readouterr()
    code, out = _hook(app, capsys, json.dumps({"cwd": str(tmp_path), "hook_event_name": event}))
    assert code == 0
    doc = json.loads(out)["hookSpecificOutput"]
    assert doc == {"hookEventName": event, "additionalContext": charter.text(domain)}


def test_the_hook_is_silent_outside_the_project(
    tmp_path: Path,
    domain: Domain,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = App(domain, version="1", description="t")
    monkeypatch.chdir(tmp_path)
    assert _hook(app, capsys, json.dumps({"cwd": str(tmp_path)})) == (0, "")
    assert _hook(app, capsys, "not json") == (0, "")
