# SPDX-License-Identifier: Apache-2.0
"""``teaimforge new-team``: the generated team works as generated."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from teaimforge import scaffold
from teaimforge.errors import ForgeError


def test_the_core_pin_is_this_minor_release() -> None:
    assert scaffold.core_pin("0.22.0") == ">=0.22,<0.23"
    assert scaffold.core_pin("1.4.2") == ">=1.4,<1.5"


@pytest.mark.parametrize("name", ["Acme", "a", "1team", "my-team", "teaimforge", "x" * 40])
def test_names_are_checked(name: str) -> None:
    with pytest.raises(ForgeError, match="lowercase"):
        scaffold.render(name, "Acme")


@pytest.mark.parametrize("title", ["", "two\nlines", 'say "hi"', "x" * 41])
def test_titles_are_checked(title: str) -> None:
    with pytest.raises(ForgeError, match="one line"):
        scaffold.render("acme", title)


def test_the_files_name_the_team() -> None:
    files = scaffold.render("acme", "Acme Works")
    assert {
        ".gitignore",
        ".mcp.json",
        ".claude-plugin/plugin.json",
        "hooks/hooks.json",
        "src/acme/domain.py",
        "src/acme/workflows.yaml",
        "tests/test_team.py",
        ".github/workflows/ci.yml",
    } <= set(files)
    leftovers = [p for p, text in files.items() if "__TEAM__" in p + text or "__TITLE__" in text]
    assert leftovers == []
    hooks = json.loads(files["hooks/hooks.json"])["hooks"]["PreToolUse"][0]["matcher"]
    assert hooks == "Bash|mcp__plugin_acme_.*|mcp__acme__.*"
    assert f'"teaimforge[mcp]{scaffold.core_pin()}"' in files["pyproject.toml"]


def test_main_and_a_folder_in_use(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert scaffold.main(["new-team", "acme", "--dir", str(tmp_path)]) == 0
    assert "Created" in capsys.readouterr().out
    assert scaffold.main(["new-team", "acme", "--dir", str(tmp_path)]) == 4
    assert "already has files" in capsys.readouterr().err


def test_the_generated_team_passes_its_own_tests(tmp_path: Path) -> None:
    team = scaffold.new_team("acme", "Acme Works", tmp_path)
    env = {**os.environ, "PYTHONPATH": str(team / "src")}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts="],
        cwd=team,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-2000:]


@pytest.mark.skipif(shutil.which("ruff") is None, reason="needs ruff")
@pytest.mark.parametrize("name", ["ab", "a" * 31])
def test_the_generated_team_is_lint_clean(tmp_path: Path, name: str) -> None:
    team = scaffold.new_team(name, "T" * 40, tmp_path)
    for args in (["check", "--no-cache", "."], ["format", "--no-cache", "--check", "."]):
        result = subprocess.run(
            ["ruff", *args], cwd=team, capture_output=True, text=True, timeout=120, check=False
        )
        assert result.returncode == 0, result.stdout + result.stderr
