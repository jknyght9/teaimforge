# SPDX-License-Identifier: Apache-2.0
"""The team's definition: what it works on, who does it, and its rules.

Start here. Everything the core does (the log, items, gates, findings,
messages, walls, autonomy, notifications, the command line and the MCP tools)
follows from this definition. Rename the roles, item types and gates to your
team's own, and edit ``workflows.yaml`` to match.
"""

from __future__ import annotations

from importlib.resources import files
from types import MappingProxyType

from teaimforge.domain import Domain, GateKind, ItemType, MessageRule, Wall
from teaimforge.schema import Field
from teaimforge.workflow import BUILTIN_CHECKS, load_workflows

#: The team's roles. The core adds ``orchestrator`` (the main session) and
#: ``operator`` (you, at the console). Each role has an agent in ``agents/``.
ROLES = ("worker", "reviewer")

PRIORITIES = ("high", "normal", "low")

ITEM_TYPES = (ItemType("task", "TASK"),)

#: Front-matter fields after the core's, in file order.
ITEM_SCHEMA = MappingProxyType(
    {
        "priority": Field("enum", default="normal", choices=PRIORITIES),
        "tags": Field("list", default=[], item=Field("str")),
    }
)

GATE_KINDS = (
    # The operator's ruling on finished work.
    GateKind("REVIEW", ("accept", "revise", "reject"), item_types=("task",)),
)

#: Who may message whom; every other pair is denied.
MESSAGE_RULES = (
    MessageRule(("worker",), ("reviewer",), ("question",)),
    MessageRule(("reviewer",), ("worker",), ("answer", "finding")),
)

#: Files only the command line changes. Agents read the record through it.
WALLS = (
    Wall(
        "state",
        ("*",),
        read=("{state}/events.jsonl", "{state}/migrations/**", "{state}/.git/**"),
        write=(
            "{state}/events.jsonl",
            "{state}/.lock",
            "{state}/.index.sqlite",
            "{state}/LEDGER.md",
            "{state}/insights/INSIGHTS.md",
            "{state}/archive/**",
            "{state}/migrations/**",
            "{state}/.git/**",
            "{state}/.gitignore",
            "{state}/config.yaml",
            ".claude/**",
            ".mcp.json",
            "~/.claude/**",
        ),
        reason="change these through __TEAM__ or an operator decision",
    ),
)

#: The team's rules for its agents, given after the core's charter at the start of
#: every session and subagent. Say what the record expects, as plain statements.
RULES = ("A task is moved to REVIEW only when its work is finished and checked.",)

#: The team's own limits; they join the ``limits`` section of config.yaml.
LIMITS = MappingProxyType({"work_passes": Field("int", default=3, minimum=1)})

WORKFLOWS_FILE = "workflows.yaml"
WORKFLOWS = load_workflows(
    files("__TEAM__").joinpath(WORKFLOWS_FILE).read_text(encoding="utf-8"),
    WORKFLOWS_FILE,
    BUILTIN_CHECKS,
)

DOMAIN = Domain(
    name="__TEAM__",
    title="__TITLE__",
    state_dir=".__TEAM__",
    env_prefix="__PREFIX__",
    roles=ROLES,
    item_types=ITEM_TYPES,
    item_schema=ITEM_SCHEMA,
    workflows=WORKFLOWS,
    gate_kinds=GATE_KINDS,
    finding_sources=("reviewer",),
    message_rules=MESSAGE_RULES,
    walls=WALLS,
    rules=RULES,
    limits=LIMITS,
    # Each move into WORK is one pass; past limits.work_passes it is refused and
    # escalated to the operator.
    entry_limits={"WORK": "work_passes"},
)
