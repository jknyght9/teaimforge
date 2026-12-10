# SPDX-License-Identifier: Apache-2.0
"""FEAT-0013: strict, domain-extensible configuration and project set-up."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from teaimforge.config import (
    CORE_SCHEMA,
    default_config_text,
    ensure_gitignored,
    init_project,
    load_config,
    parse_config,
    schema_for,
)
from teaimforge.domain import Domain
from teaimforge.errors import ExitCode, ForgeError
from teaimforge.paths import Layout, find_root
from teaimforge.schema import Field


def parse(text: str, domain: Domain) -> dict[str, Any]:
    return dict(parse_config(text, domain, Path("config.yaml")).data)


def test_init_creates_state_config_log_and_gitignore(tmp_path: Path, domain: Domain) -> None:
    layout = init_project(tmp_path, domain, "demo")
    assert layout.state == tmp_path.resolve() / ".testforge"
    assert layout.config.is_file()
    assert layout.events.is_file()
    assert layout.events.stat().st_size == 0
    assert (layout.state.stat().st_mode & 0o777) == 0o700
    assert "/.testforge/" in (tmp_path / ".gitignore").read_text().splitlines()
    config = load_config(layout, domain)
    assert config["project"] == "demo"
    assert config["autonomy"] == "gated"
    assert config["widgets"]["max"] == 3


def test_init_uses_directory_name_by_default(tmp_path: Path, domain: Domain) -> None:
    root = tmp_path / "my-app"
    root.mkdir()
    layout = init_project(root, domain)
    assert load_config(layout, domain)["project"] == "my-app"


def test_init_refuses_twice(tmp_path: Path, domain: Domain) -> None:
    init_project(tmp_path, domain, "demo")
    with pytest.raises(ForgeError) as exc:
        init_project(tmp_path, domain, "demo")
    assert exc.value.code == ExitCode.REFUSED
    assert exc.value.reason == "already_initialized"


def test_init_needs_an_existing_root(tmp_path: Path, domain: Domain) -> None:
    with pytest.raises(ForgeError) as exc:
        init_project(tmp_path / "missing", domain)
    assert exc.value.code == ExitCode.NOT_FOUND


@pytest.mark.parametrize(
    ("existing", "expect_added"),
    [
        ("", True),
        ("node_modules/\n", True),
        ("node_modules/", True),  # no trailing newline
        ("/.testforge/\n", False),
        (".testforge/\n", False),
        (".testforge\n", False),
    ],
)
def test_gitignore_entry(tmp_path: Path, domain: Domain, existing: str, expect_added: bool) -> None:
    if existing:
        (tmp_path / ".gitignore").write_text(existing)
    assert ensure_gitignored(tmp_path, domain) is expect_added
    lines = (tmp_path / ".gitignore").read_text().splitlines()
    assert any(line.strip().strip("/") == ".testforge" for line in lines)
    assert ensure_gitignored(tmp_path, domain) is False


def test_unknown_key_is_rejected_and_named(domain: Domain) -> None:
    with pytest.raises(ForgeError) as exc:
        parse("schema: 1\nproject: x\nautonomny: gated\n", domain)
    assert exc.value.code == ExitCode.DATA
    assert int(exc.value.code) == 5
    assert exc.value.reason == "config_unknown_key"
    assert "autonomny" in exc.value.detail


def test_unknown_nested_key_is_named_with_its_path(domain: Domain) -> None:
    with pytest.raises(ForgeError) as exc:
        parse("schema: 1\nproject: x\nlimits:\n  verify_cyles: 2\n", domain)
    assert "limits.verify_cyles" in exc.value.detail


def test_domain_keys_are_validated(domain: Domain) -> None:
    data = parse("schema: 1\nproject: x\nwidgets:\n  max: 9\n  colors: [red]\n", domain)
    assert data["widgets"] == {"max": 9, "colors": ["red"]}
    with pytest.raises(ForgeError):
        parse("schema: 1\nproject: x\nwidgets:\n  max: 0\n", domain)


def test_defaults_are_filled(domain: Domain) -> None:
    data = parse("schema: 1\nproject: x\n", domain)
    assert data["limits"] == {
        "tokens_per_item": 400_000,
        "state_file_mb": 5,
        "run_minutes": 120,
        "run_tool_calls": 500,
        "budget_mode": "warn",
    }
    assert data["messaging"]["urgent_escalate_after"] == "2h"
    assert data["notify"]["about"] == ["gate_opened", "escalation"]
    assert data["notify"]["slack"] == {"webhook_env": None}
    assert "publish" not in data and "models" not in data


@pytest.mark.parametrize(
    "text",
    [
        "project: x\n",  # schema missing
        "schema: 1\n",  # project missing
        "schema: one\nproject: x\n",
        "schema: 1\nproject: x\nautonomy: yolo\n",
        "schema: 1\nproject: x\nmessaging:\n  urgent_escalate_after: soon\n",
        "- just\n- a list\n",
    ],
)
def test_invalid_config_exits_5(domain: Domain, text: str) -> None:
    with pytest.raises(ForgeError) as exc:
        parse(text, domain)
    assert exc.value.code == ExitCode.DATA


def test_yaml_syntax_error(domain: Domain) -> None:
    with pytest.raises(ForgeError) as exc:
        parse("schema: [1\n", domain)
    assert exc.value.reason == "config_parse"


def test_empty_file_reports_missing_keys(domain: Domain) -> None:
    with pytest.raises(ForgeError) as exc:
        parse("", domain)
    assert "is required" in exc.value.detail


def test_newer_schema_is_refused(domain: Domain) -> None:
    with pytest.raises(ForgeError) as exc:
        parse("schema: 4\nproject: x\n", domain)
    assert exc.value.reason == "config_schema_newer"


def test_missing_config_file(tmp_path: Path, domain: Domain) -> None:
    layout = Layout.at(tmp_path, domain)
    with pytest.raises(ForgeError) as exc:
        load_config(layout, domain)
    assert exc.value.code == ExitCode.NOT_FOUND


def test_domain_may_not_redefine_core_keys() -> None:
    bad = Domain("badforge", "Bad", ".badforge", "BAD", config_schema={"project": Field("int")})
    with pytest.raises(ValueError, match="redefines core config keys"):
        schema_for(bad)


def test_default_config_quotes_odd_project_names(domain: Domain) -> None:
    text = default_config_text(domain, "yes: no # odd")
    assert parse(text, domain)["project"] == "yes: no # odd"


def test_core_schema_keys_are_documented() -> None:
    assert set(CORE_SCHEMA) == {
        "schema",
        "project",
        "autonomy",
        "limits",
        "signals",
        "schedule",
        "escalation",
        "messaging",
        "notify",
        "workflows",
        "backup",
    }


def test_find_root_walks_up(layout: Layout, domain: Domain) -> None:
    deep = layout.root / "a" / "b"
    deep.mkdir(parents=True)
    assert find_root(domain, start=deep).root == layout.root


def test_find_root_explicit(layout: Layout, domain: Domain, tmp_path: Path) -> None:
    assert find_root(domain, explicit=layout.root).state == layout.state
    with pytest.raises(ForgeError) as exc:
        find_root(domain, explicit=tmp_path / "elsewhere")
    assert exc.value.reason == "not_initialized"


def test_find_root_not_found(tmp_path: Path, domain: Domain) -> None:
    with pytest.raises(ForgeError) as exc:
        find_root(domain, start=tmp_path)
    assert exc.value.code == ExitCode.NOT_FOUND


def test_the_forge_section_became_publish(domain: Domain) -> None:
    publishing = {
        "publish": Field("section", children={"kind": Field("str"), "repo": Field("str")})
    }
    domain = replace(domain, config_schema={**domain.config_schema, **publishing})
    data = parse("schema: 1\nproject: x\nforge:\n  kind: github\n  repo: me/x\n", domain)
    assert data["publish"]["kind"] == "github"
    assert data["publish"]["repo"] == "me/x"
    assert data["schema"] == 3
    with pytest.raises(ForgeError) as exc:
        parse("schema: 1\nproject: x\nforge: {}\npublish: {}\n", domain)
    assert exc.value.reason == "config_conflict"
    with pytest.raises(ForgeError) as exc:
        parse("schema: 2\nproject: x\nforge:\n  kind: github\n", domain)
    assert exc.value.code == ExitCode.DATA


def test_unbuilt_notify_settings_are_removed(domain: Domain) -> None:
    old = (
        "schema: 2\nproject: x\n"
        "notify:\n  digest: daily\n  adapters: {}\n  quiet_hours: 22:00-07:00\n"
    )
    data = parse(old, domain)
    assert data["schema"] == 3
    assert data["notify"]["quiet_hours"] == "22:00-07:00"
    assert "digest" not in data["notify"] and "adapters" not in data["notify"]
