# SPDX-License-Identifier: Apache-2.0
"""Shared fixtures: a throwaway domain and an initialized project."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from teaimforge.config import init_project
from teaimforge.domain import Domain, GateKind, ItemType, MessageRule, Parent, Wall
from teaimforge.events import EventStore
from teaimforge.paths import Layout
from teaimforge.schema import Field
from teaimforge.workflow import (
    BUILTIN_CHECKS,
    CheckContext,
    Outcome,
    load_workflows,
    pending_check,
    simple_check,
)

WORKFLOWS_YAML = """
schema: 1
workflows:
  widget:
    initial: INTAKE
    terminal: [DONE, ARCHIVED]
    transitions:
      - {from: INTAKE, to: BUILD}
      - {from: BUILD, to: REVIEW, requires: [made]}
      - {from: REVIEW, to: BUILD, requires: ["gate_revise:G2/implementation"]}
      - {from: REVIEW, to: DONE, requires: ["gate:G2", "gate_if_opened:CONTAINER"]}
      - {from: DONE, to: ARCHIVED, via: archive}
      - {from: ABANDONED, to: ARCHIVED, via: archive}
  gizmo:
    initial: NEW
    terminal: [SHIPPED]
    park: false
    abandon_requires: ["gate:SCRAP"]
    transitions:
      - {from: NEW, to: SHIPPED, requires: ["field_in:priority=high"]}
      - {from: NEW, to: SHIPPED, requires: [blessed]}
      - {from: NEW, to: HELD, requires: ["gate_ruled:RISK=accept"]}
      - {from: HELD, to: NEW, requires: ["gate_pending:RISK"]}
"""


def _made(ctx: CheckContext) -> Outcome:
    made = any(e["type"] == "widget_made" and e.get("item") == ctx.item.id for e in ctx.events)
    return Outcome(True) if made else Outcome(False, "no widget_made event")


TEST_CHECKS = {
    "made": simple_check("widget made", _made),
    "blessed": pending_check("blessed by the guild"),
}

TEST_DOMAIN = Domain(
    name="testforge",
    title="Testforge",
    state_dir=".testforge",
    env_prefix="TESTFORGE",
    event_types=("widget_made",),
    roles=("developer", "verifier"),
    item_types=(
        ItemType("widget", "WID", parent=Parent("box", ("gizmo",))),
        ItemType("gizmo", "GIZ", path="gizmos/{id}/gizmo.md", initial_state="NEW"),
    ),
    item_schema={
        "priority": Field("enum", default="normal", choices=("high", "normal", "low")),
        "owner": Field("str", nullable=True),
        "tags": Field("list", default=[], item=Field("str")),
        "severity": Field("enum", nullable=True, choices=("high", "low")),
        "box": Field("str", nullable=True),
    },
    gate_kinds=(
        GateKind("G2", ("accept", "revise", "reject"), revise_targets=("implementation", "spec")),
        GateKind("CONTAINER", ("accept", "reject")),
        GateKind("PEER", ("accept", "reject")),
        GateKind("SCRAP", ("accept", "reject"), item_types=("gizmo",), note_required=("accept",)),
        GateKind(
            "RISK",
            ("accept", "share", "reject"),
            note_required=("accept", "share"),
            review_required=("accept", "share"),
            party_required=("share",),
        ),
        GateKind("BUDGET", ("accept", "reject"), project=True),
    ),
    desk_only=("BUDGET", "SCRAP", "RISK-high"),
    finding_sources=("developer", "verifier"),
    no_accept_sources=("verifier",),
    archivers=("developer",),
    walls=(
        Wall(
            "review",
            ("verifier",),
            read=("{state}/active/{item}/notes/**",),
            write=("{state}/active/{item}/notes/**",),
            while_states=("REVIEW",),
            reason="the reviewer judges the work, not the notes",
        ),
        Wall("gizmos", ("*",), exempt=("developer",), item_types=("gizmo",)),
        Wall(
            "state",
            ("*",),
            read=("{state}/events.jsonl",),
            write=("{state}/events.jsonl", "{state}/config.yaml", ".claude/**", "~/.claude/**"),
        ),
    ),
    message_rules=(
        MessageRule(("developer",), ("verifier",), ("question",)),
        MessageRule(("verifier",), ("developer",)),
    ),
    workflows=load_workflows(WORKFLOWS_YAML, "test", {**BUILTIN_CHECKS, **TEST_CHECKS}),
    checks=TEST_CHECKS,
    config_schema={
        "widgets": Field(
            "section",
            children={
                "max": Field("int", default=3, minimum=1),
                "colors": Field("list", default=[], item=Field("str")),
            },
        ),
    },
    default_config="widgets:\n  max: 3\n",
)


@pytest.fixture
def domain() -> Domain:
    return TEST_DOMAIN


@pytest.fixture
def layout(tmp_path: Path, domain: Domain) -> Layout:
    return init_project(tmp_path, domain, "demo")


@pytest.fixture
def store(layout: Layout, domain: Domain) -> EventStore:
    return EventStore(layout, domain, lock_timeout=2.0)


@pytest.fixture
def workflows_yaml() -> str:
    """The test domain's workflow file."""
    return WORKFLOWS_YAML


@pytest.fixture
def test_checks() -> dict[str, Any]:
    """The test domain's own checks (the same mapping the domain holds)."""
    return TEST_CHECKS
