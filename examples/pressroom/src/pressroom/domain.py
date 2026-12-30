# SPDX-License-Identifier: Apache-2.0
"""Press Room: a three-role writing team for articles and blog posts.

A post is researched, written and edited, then published only when the
operator approves it. The researcher alone writes sources, the writer alone
writes posts, and the editor reviews without writing either, so no one can
change the evidence to fit the story and nothing grades its own work.
"""

from __future__ import annotations

from importlib.resources import files
from types import MappingProxyType

from teaimforge.domain import Domain, GateKind, ItemType, MessageRule, Wall
from teaimforge.schema import Field
from teaimforge.workflow import BUILTIN_CHECKS, load_workflows

#: The team's roles. The core adds ``orchestrator`` (the main session) and
#: ``operator`` (you, at the console). Each role has an agent in ``agents/``.
ROLES = ("researcher", "writer", "editor")

PRIORITIES = ("high", "normal", "low")

ITEM_TYPES = (ItemType("post", "POST", initial_state="RESEARCH"),)

#: Front-matter fields after the core's, in file order.
ITEM_SCHEMA = MappingProxyType(
    {
        "priority": Field("enum", default="normal", choices=PRIORITIES),
        "tags": Field("list", default=[], item=Field("str")),
    }
)

GATE_KINDS = (
    # The operator's decision to publish. Desk-only: no approval or autonomy level covers it.
    GateKind("PUBLISH", ("accept", "revise", "reject"), item_types=("post",)),
)

#: Who may message whom; every other pair is denied.
MESSAGE_RULES = (
    MessageRule(("writer",), ("researcher",), ("question",)),
    MessageRule(("researcher",), ("writer",), ("answer",)),
    MessageRule(("editor",), ("writer",), ("finding",)),
)

WALLS = (
    # Files only the command line changes. Agents read the record through it.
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
        reason="change these through pressroom or an operator decision",
    ),
    Wall(
        "drafts",
        ("researcher", "editor"),
        write=("posts/**",),
        reason="only the writer writes a post",
    ),
    Wall(
        "sources",
        ("writer", "editor"),
        write=("research/**",),
        reason="sources come from the researcher",
    ),
)

#: The team's rules for its agents, given after the core's charter at the start of
#: every session and subagent.
RULES = ("Every factual claim in a post points to a note in research/.",)

#: The team's own limits; they join the ``limits`` section of config.yaml.
LIMITS = MappingProxyType({"drafts": Field("int", default=3, minimum=1)})

WORKFLOWS_FILE = "workflows.yaml"
WORKFLOWS = load_workflows(
    files("pressroom").joinpath(WORKFLOWS_FILE).read_text(encoding="utf-8"),
    WORKFLOWS_FILE,
    BUILTIN_CHECKS,
)

DOMAIN = Domain(
    name="pressroom",
    title="Press Room",
    state_dir=".pressroom",
    env_prefix="PRESSROOM",
    roles=ROLES,
    item_types=ITEM_TYPES,
    item_schema=ITEM_SCHEMA,
    workflows=WORKFLOWS,
    gate_kinds=GATE_KINDS,
    desk_only=("PUBLISH",),
    finding_sources=("editor",),
    message_rules=MESSAGE_RULES,
    walls=WALLS,
    rules=RULES,
    limits=LIMITS,
    # Each move into DRAFT is one draft; past limits.drafts it is refused and
    # escalated to the operator.
    entry_limits={"DRAFT": "drafts"},
)
