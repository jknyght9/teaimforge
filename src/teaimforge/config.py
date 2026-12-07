# SPDX-License-Identifier: Apache-2.0
"""Strict, domain-extensible configuration (CORE.md §3) and project set-up."""

from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .domain import Domain
from .errors import ExitCode, ForgeError
from .paths import Layout
from .schema import Field, validate
from .upgrade import upgrade
from .versions import CONFIG_SCHEMA_VERSION
from .workflow import OVERRIDES_SCHEMA, apply_overrides

AUTONOMY = ("supervised", "gated", "delegated", "unattended")
BUDGET_MODES = ("warn", "enforce")
SIGNAL_OUTCOMES = ("item", "escalate", "wake")

CORE_SCHEMA: Mapping[str, Field] = {
    "schema": Field("int", required=True, minimum=1),
    "project": Field("str", required=True),
    "autonomy": Field("enum", default="gated", choices=AUTONOMY),
    "limits": Field(
        "section",
        children={
            "build_attempts": Field("int", default=5, minimum=1),
            "verify_cycles": Field("int", default=3, minimum=1),
            "tokens_per_item": Field("int", default=400_000, minimum=1),
            "state_file_mb": Field("int", default=5, minimum=1),
            "run_minutes": Field("int", default=120, minimum=1),
            "run_tool_calls": Field("int", default=500, minimum=1),
            "budget_mode": Field("enum", default="warn", choices=BUDGET_MODES),
        },
    ),
    "signals": Field(
        "map",
        default={},
        item=Field(
            "map",
            item=Field(
                "section",
                children={
                    "becomes": Field("enum", default="wake", choices=SIGNAL_OUTCOMES),
                    "type": Field("str", nullable=True),
                },
            ),
        ),
    ),
    "schedule": Field("section", children={"every": Field("duration", nullable=True)}),
    "escalation": Field(
        "section",
        children={"park_after": Field("duration", default="24h")},
    ),
    "models": Field("map", default={}, item=Field("str")),
    "messaging": Field(
        "section",
        children={
            "pairs_remove": Field("list", default=[], item=Field("str")),
            "urgent_escalate_after": Field("duration", default="2h"),
        },
    ),
    "notify": Field(
        "section",
        children={
            "adapters": Field("map", default={}, item=Field("map", item=Field("str"))),
            "digest": Field("str", default=None),
            "quiet_hours": Field("str", default=None),
            "desk_only": Field("list", default=[], item=Field("str")),
        },
    ),
    "workflows": OVERRIDES_SCHEMA,
    "publish": Field(
        "section",
        children={
            "kind": Field("enum", default="none", choices=("none", "github", "forgejo")),
            "repo": Field("str", default=None),
            "mode": Field("enum", default="push", choices=("push", "push+intake")),
            "sanitize": Field("str", default="none"),
        },
    ),
    "backup": Field(
        "section",
        children={
            "recipients": Field("list", default=[], item=Field("str")),
            "dir": Field("str", default=None),
        },
    ),
}


@dataclass(frozen=True)
class Config:
    """A validated configuration: core keys plus the domain's keys."""

    data: Mapping[str, Any]
    path: Path

    def __getitem__(self, key: str) -> Any:
        return self.data[key]


def schema_for(domain: Domain) -> Field:
    """The full schema: core keys plus the domain's. A domain may not redefine a core key."""
    clash = sorted(set(CORE_SCHEMA) & set(domain.config_schema))
    if clash:
        raise ValueError(f"domain {domain.name!r} redefines core config keys: {clash}")
    return Field("section", children={**CORE_SCHEMA, **domain.config_schema})


def parse_config(text: str, domain: Domain, path: Path) -> Config:
    """Validate config text. Unknown keys and wrong types exit 5 (DATA)."""
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ForgeError(ExitCode.DATA, "config_parse", f"{path}: {exc}") from exc
    if raw is None:
        raw = {}
    raw = upgrade("config", raw, domain, str(path))
    data = validate(raw, schema_for(domain), "")
    if data["schema"] > CONFIG_SCHEMA_VERSION:
        raise ForgeError(
            ExitCode.DATA,
            "config_schema_newer",
            f"{path}: schema {data['schema']} is newer than this version supports "
            f"({CONFIG_SCHEMA_VERSION}); upgrade {domain.name}",
        )
    if data["workflows"]:
        apply_overrides(domain.workflows, data["workflows"], domain.all_checks, domain)
    try:
        domain.check_desk_only(data["notify"]["desk_only"])
    except ValueError as exc:
        raise ForgeError(ExitCode.DATA, "config_invalid", f"{path}: notify.{exc}") from exc
    try:
        domain.check_pairs_remove(data["messaging"]["pairs_remove"])
    except ValueError as exc:
        raise ForgeError(ExitCode.DATA, "config_invalid", f"{path}: messaging.{exc}") from exc
    return Config(data=data, path=path)


def load_config(layout: Layout, domain: Domain) -> Config:
    """Load ``<state>/config.yaml``."""
    try:
        text = layout.config.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ForgeError(
            ExitCode.NOT_FOUND, "config_missing", f"{layout.config} does not exist"
        ) from exc
    return parse_config(text, domain, layout.config)


def default_config_text(domain: Domain, project: str) -> str:
    """The config written by ``init``: core essentials plus the domain's defaults."""
    lines = [
        f"# {domain.title} configuration. Unknown keys are errors.",
        f"schema: {CONFIG_SCHEMA_VERSION}",
        f"project: {json.dumps(project, ensure_ascii=False)}",  # JSON strings are valid YAML
        "autonomy: gated",
    ]
    text = "\n".join(lines) + "\n"
    if domain.default_config:
        text += domain.default_config.rstrip("\n") + "\n"
    return text


def init_project(root: Path, domain: Domain, project: str | None = None) -> Layout:
    """Create the state folder, its config and event log, and the .gitignore entry.

    Refuses (exit 2) if the state folder already exists.
    """
    layout = Layout.at(root, domain)
    if not layout.root.is_dir():
        raise ForgeError(ExitCode.NOT_FOUND, "root_missing", f"{layout.root} does not exist")
    if layout.state.exists():
        raise ForgeError(ExitCode.REFUSED, "already_initialized", f"{layout.state} already exists")
    name = project or layout.root.name
    text = default_config_text(domain, name)
    parse_config(text, domain, layout.config)  # the default must always validate
    layout.state.mkdir(mode=0o700)
    layout.config.write_text(text, encoding="utf-8")
    layout.events.touch(mode=0o600)
    ensure_gitignored(layout.root, domain)
    init_state_repo(layout)
    return layout


#: Kept out of the state folder's own git history: the lock and caches.
STATE_GITIGNORE = ".lock\n.index.sqlite\n.run.json\n.identity/\n.*.tmp\n"


def init_state_repo(layout: Layout) -> bool:
    """Make the state folder a git repository of its own. False if git is not installed.

    History, diffs and an encrypted private remote come from this repository; it
    never shares history with the product repository, which ignores the folder.
    """
    git = shutil.which("git")
    if git is None:
        return False
    (layout.state / ".gitignore").write_text(STATE_GITIGNORE, encoding="utf-8")
    try:
        subprocess.run(  # noqa: S603 - fixed arguments, git from PATH
            [git, "init", "--quiet", str(layout.state)],
            check=True,
            capture_output=True,
        )  # nosec B603
    except (OSError, subprocess.CalledProcessError):
        return False
    return True


def ensure_gitignored(root: Path, domain: Domain) -> bool:
    """Make sure ``.gitignore`` ignores the state folder. Returns True if it was added."""
    entry = f"/{domain.state_dir}/"
    gitignore = root / ".gitignore"
    existing = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
    accepted = {entry, f"{domain.state_dir}/", domain.state_dir, f"/{domain.state_dir}"}
    if any(line.strip() in accepted for line in existing.splitlines()):
        return False
    prefix = "" if not existing or existing.endswith("\n") else "\n"
    note = f"# {domain.title} state is private and never committed\n"
    gitignore.write_text(existing + prefix + note + entry + "\n", encoding="utf-8")
    return True
