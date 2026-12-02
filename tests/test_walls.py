# SPDX-License-Identifier: Apache-2.0
"""Walls: path and item checks, violation events, and the lane-guard hook."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from teaimforge.domain import Domain, Wall
from teaimforge.errors import ExitCode, ForgeError
from teaimforge.findings import Findings
from teaimforge.identity import Identity, run_hook
from teaimforge.items import Item, Items
from teaimforge.paths import Layout
from teaimforge.walls import READ, WRITE, item_denial, lane_guard_hook, path_denial

OP = Identity("operator", "console")
DEV = Identity("developer", "s1")
VER = Identity("verifier", "s2")
SESSION = "6f1c2a9e-0b7d-4e55-9a3c-1d2e3f405162"


def refused(call: Any) -> ForgeError:
    with pytest.raises(ForgeError) as err:
        call()
    return err.value


@pytest.fixture
def item(layout: Layout, domain: Domain) -> Item:
    items = Items(layout, domain, OP)
    widget = items.create("widget", "Login form", {})
    items.move(widget.id, "BUILD")
    return items.get(widget.id)


def under_review(layout: Layout, domain: Domain, item: Item) -> None:
    items = Items(layout, domain, OP)
    items.store.append("widget_made", actor="developer", session="s", item=item.id, title="W")
    items.move(item.id, "REVIEW")


def violations(layout: Layout, domain: Domain) -> list[dict[str, Any]]:
    return [e for e in Items(layout, domain).store.events() if e["type"] == "wall_violation"]


# --- the model ---------------------------------------------------------------------


def test_who_a_wall_restricts() -> None:
    narrow = Wall("w", ("verifier",), read=("x",))
    broad = Wall("w", ("*",), exempt=("developer",), read=("x",))
    assert narrow.restricts("verifier")
    assert not narrow.restricts("developer")
    assert not narrow.restricts(None)
    assert broad.restricts("verifier")
    assert broad.restricts("orchestrator")
    assert broad.restricts(None)
    assert not broad.restricts("developer")
    assert not broad.restricts("operator")


@pytest.mark.parametrize(
    ("wall", "message"),
    [
        (Wall("w", ("ceo",), read=("x",)), "unknown roles"),
        (Wall("w", (), read=("x",)), "unknown roles"),
        (Wall("w", ("*",)), "denies nothing"),
        (Wall("w", ("*",), item_types=("sprocket",)), "unknown item types"),
        (Wall("w", ("*",), read=("/etc/passwd",)), "relative or ~/"),
        (Wall("w", ("*",), write=("../up",)), "relative or ~/"),
    ],
)
def test_bad_walls(domain: Domain, wall: Wall, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        Domain(**{**domain.__dict__, "walls": (wall,)})


def test_wall_names_are_unique(domain: Domain) -> None:
    wall = Wall("w", ("*",), read=("x",))
    with pytest.raises(ValueError, match="duplicate wall"):
        Domain(**{**domain.__dict__, "walls": (wall, wall)})


# --- paths -------------------------------------------------------------------------


def test_the_reviewer_cannot_read_notes_while_reviewing(
    layout: Layout, domain: Domain, item: Item
) -> None:
    notes = layout.state / "active" / item.id / "notes" / "dev.md"
    events = list(Items(layout, domain).store.events())
    assert path_denial(domain, layout, "verifier", action=READ, path=notes, events=events) is None
    under_review(layout, domain, item)
    events = list(Items(layout, domain).store.events())
    denial = path_denial(domain, layout, "verifier", action=READ, path=notes, events=events)
    assert denial is not None
    assert denial.wall.name == "review"
    assert denial.target == f".testforge/active/{item.id}/notes/dev.md"
    assert denial.message().endswith("the reviewer judges the work, not the notes")
    assert path_denial(domain, layout, "developer", action=READ, path=notes, events=events) is None
    spec = layout.state / "active" / item.id / "spec.md"
    assert path_denial(domain, layout, "verifier", action=READ, path=spec, events=events) is None


@pytest.mark.parametrize(
    ("relative", "action", "denied"),
    [
        (".testforge/events.jsonl", READ, True),
        (".testforge/events.jsonl", WRITE, True),
        (".testforge/config.yaml", WRITE, True),
        (".testforge/config.yaml", READ, False),
        (".claude/agents/developer.md", WRITE, True),
        (".claude/settings.json", WRITE, True),
        (".claude/settings.json", READ, False),
        ("src/app.py", WRITE, False),
    ],
)
def test_state_and_agent_files(
    layout: Layout, domain: Domain, relative: str, action: str, denied: bool
) -> None:
    path = layout.root / relative
    for role in ("developer", "orchestrator"):
        found = path_denial(domain, layout, role, action=action, path=path)
        assert (found is not None) is denied, (role, relative, action)
    assert path_denial(domain, layout, "operator", action=action, path=path) is None


def test_home_patterns_and_paths_outside_the_repository(
    layout: Layout, domain: Domain, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    settings = home / ".claude" / "settings.json"
    denial = path_denial(domain, layout, "developer", action=WRITE, path=settings)
    assert denial is not None and denial.target == "~/.claude/settings.json"
    elsewhere = tmp_path / "elsewhere.txt"
    assert path_denial(domain, layout, "developer", action=WRITE, path=elsewhere) is None


# --- items -------------------------------------------------------------------------


def test_item_writes_behind_a_wall_are_recorded_and_refused(layout: Layout, domain: Domain) -> None:
    verifier_items = Items(layout, domain, VER)
    err = refused(lambda: verifier_items.create("gizmo", "G", {}))
    assert (err.code, err.reason) == (ExitCode.REFUSED, "wall")
    assert "wall gizmos denies write of new gizmo" in err.detail
    (event,) = violations(layout, domain)
    assert (event["actor"], event["data"]) == (
        "verifier",
        {"wall": "gizmos", "action": "write", "attempted": "new gizmo", "denied": True},
    )
    assert [e for e in verifier_items.store.events() if e["type"] == "created"] == []
    gizmo = Items(layout, domain, DEV).create("gizmo", "G", {})
    assert refused(lambda: verifier_items.rename(gizmo.id, "H")).reason == "wall"
    assert refused(lambda: verifier_items.assign(gizmo.id, "developer")).reason == "wall"
    assert refused(lambda: Findings(layout, domain, VER).add(gizmo.id, "low", "x")).reason == (
        "wall"
    )
    assert item_denial(domain, "developer", "gizmo", "x") is None
    assert item_denial(domain, "verifier", "widget", "x") is None


# --- the hook ----------------------------------------------------------------------


def hook_input(
    layout: Layout, tool: str, agent_type: str | None, **tool_input: Any
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "session_id": SESSION,
        "hook_event_name": "PreToolUse",
        "cwd": str(layout.root),
        "tool_name": tool,
        "tool_input": tool_input,
    }
    if agent_type is not None:
        doc["agent_type"] = agent_type
    return doc


def test_the_hook_denies_reading_notes_under_review(
    layout: Layout, domain: Domain, item: Item
) -> None:
    under_review(layout, domain, item)
    notes = f".testforge/active/{item.id}/notes/dev.md"
    decision = lane_guard_hook(domain, hook_input(layout, "Read", "verifier", file_path=notes))
    assert decision.decision == "deny"
    assert decision.reason is not None and "wall review" in decision.reason
    (event,) = violations(layout, domain)
    assert (event["actor"], event["session"], event["data"]["attempted"]) == (
        "verifier",
        SESSION,
        notes,
    )
    allowed = lane_guard_hook(domain, hook_input(layout, "Read", "developer", file_path=notes))
    assert allowed.decision is None


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Write", {"file_path": ".claude/agents/verifier.md", "content": "x"}),
        ("Edit", {"file_path": ".testforge/config.yaml", "old_string": "a", "new_string": "b"}),
        ("MultiEdit", {"file_path": ".testforge/events.jsonl", "edits": []}),
        ("Read", {"file_path": ".testforge/events.jsonl"}),
        ("Grep", {"pattern": "x", "path": ".testforge/events.jsonl"}),
        ("Bash", {"command": "cat .testforge/events.jsonl"}),
        ("Bash", {"command": "echo '{}' > .claude/settings.json"}),
        ("Bash", {"command": "sed -i s/a/b/ --in-place=.testforge/config.yaml"}),
        ("Bash", {"command": "cp x ~/.claude/settings.json"}),
    ],
)
def test_the_hook_protects_state_and_agent_files(
    layout: Layout,
    domain: Domain,
    tool: str,
    tool_input: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(layout.root.parent))
    (layout.root.parent / ".claude").mkdir(exist_ok=True)
    decision = lane_guard_hook(domain, hook_input(layout, tool, None, **tool_input))
    assert decision.decision == "deny", tool_input
    (event,) = violations(layout, domain)
    assert event["actor"] == "orchestrator"


def test_agents_with_no_role_are_named_in_the_violation(layout: Layout, domain: Domain) -> None:
    decision = lane_guard_hook(
        domain, hook_input(layout, "Read", "Explore", file_path=".testforge/events.jsonl")
    )
    assert decision.decision == "deny"
    (event,) = violations(layout, domain)
    assert (event["actor"], event["data"]["agent_type"]) == ("orchestrator", "Explore")


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Read", {"file_path": "src/app.py"}),
        ("Write", {"file_path": "src/app.py", "content": "x"}),
        ("Glob", {"pattern": "**/*.py"}),
        ("Grep", {"pattern": "TODO"}),
        ("Bash", {"command": "pytest -q"}),
        ("Bash", {"command": "echo 'unbalanced"}),
        ("WebFetch", {"url": "https://example.com"}),
        ("Read", {}),
    ],
)
def test_the_hook_allows_ordinary_work(
    layout: Layout, domain: Domain, tool: str, tool_input: dict[str, Any]
) -> None:
    assert (
        lane_guard_hook(domain, hook_input(layout, tool, "developer", **tool_input)).decision
        is None
    )
    assert violations(layout, domain) == []


def test_the_hook_does_nothing_outside_a_project(domain: Domain, tmp_path: Path) -> None:
    doc = {"cwd": str(tmp_path), "tool_name": "Read", "tool_input": {"file_path": "x"}}
    assert lane_guard_hook(domain, doc).decision is None


def test_the_hook_ignores_bad_tool_input(layout: Layout, domain: Domain) -> None:
    doc = {"cwd": str(layout.root), "tool_name": "Read", "tool_input": "nope"}
    assert lane_guard_hook(domain, doc).decision is None


def test_run_hook_with_lane_guard(layout: Layout, domain: Domain) -> None:
    doc = hook_input(layout, "Read", "developer", file_path=".testforge/events.jsonl")
    out = json.loads(run_hook(domain, json.dumps(doc), lane_guard_hook))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_run_hook_fails_closed_when_the_hook_fails(layout: Layout, domain: Domain) -> None:
    def broken(_domain: Domain, _input: Any) -> Any:
        raise ForgeError(ExitCode.DATA, "log_truncated", "bad log")

    out = json.loads(run_hook(domain, json.dumps({"tool_name": "Read"}), broken))
    specific = out["hookSpecificOutput"]
    assert specific["permissionDecision"] == "deny"
    assert "log_truncated" in specific["permissionDecisionReason"]


@pytest.mark.parametrize(
    "relative", [".testforge/config.yaml", ".testforge/active/WID-0001/spec.md", ".testforge"]
)
@pytest.mark.parametrize("action", [READ, WRITE])
def test_agents_from_outside_the_team_are_walled_off_its_state(
    layout: Layout, domain: Domain, relative: str, action: str
) -> None:
    found = path_denial(domain, layout, None, action=action, path=layout.root / relative)
    if relative == ".testforge":
        assert found is None  # the folder itself; its contents are walled
        return
    assert found is not None
    assert found.wall.name == "team"
    assert found.message().endswith(".testforge/ belongs to Testforge's own roles")
    for role in ("developer", "verifier", "orchestrator", "operator"):
        if relative.endswith("config.yaml") and action == WRITE:
            continue  # the domain's state wall protects it from roles too
        assert path_denial(domain, layout, role, action=action, path=layout.root / relative) is None


def test_outside_agents_may_still_touch_the_product(layout: Layout, domain: Domain) -> None:
    assert path_denial(domain, layout, None, action=WRITE, path=layout.root / "src/app.py") is None


def test_the_team_wall_name_is_the_cores(domain: Domain) -> None:
    from dataclasses import replace  # noqa: PLC0415

    with pytest.raises(ValueError, match="wall name 'team' is the core's"):
        replace(domain, walls=(Wall("team", ("*",), read=("x",)),))


# --- walls about an item's content --------------------------------------------------

CONTENT = Wall(
    "content",
    ("verifier",),
    read=("{field:owner}/**", "{parent.field:owner}/key.md", "{state}/gizmos/{parent}/**"),
    while_states=("REVIEW",),
    about=("widget",),
    reason="the reviewer judges the widget without its source",
)


@pytest.fixture
def content(domain: Domain) -> Domain:
    return Domain(**{**domain.__dict__, "walls": (*domain.walls, CONTENT)})


def _denied(layout: Layout, domain: Domain, relative: str, role: str = "verifier") -> bool:
    events = list(Items(layout, domain).store.events())
    path = layout.root / relative
    return path_denial(domain, layout, role, action=READ, path=path, events=events) is not None


def test_a_wall_can_follow_an_items_fields(layout: Layout, content: Domain) -> None:
    items = Items(layout, content, OP)
    gizmo = items.create("gizmo", "Module 2", {"owner": "course/m2"})
    widget = items.create("widget", "Quiz", {"owner": "course/m2/lessons/", "box": gizmo.id})
    items.move(widget.id, "BUILD")
    assert not _denied(layout, content, "course/m2/lessons/l1.md")
    under_review(layout, content, items.get(widget.id))
    assert _denied(layout, content, "course/m2/lessons/l1.md")
    assert _denied(layout, content, "course/m2/key.md")
    assert _denied(layout, content, f".testforge/gizmos/{gizmo.id}/gizmo.md")
    assert not _denied(layout, content, "course/m2/other.md")
    assert not _denied(layout, content, "course/m3/lessons/l1.md")
    assert not _denied(layout, content, "course/m2/lessons/l1.md", role="developer")


def test_a_missing_or_unsafe_value_never_widens_a_wall(layout: Layout, content: Domain) -> None:
    items = Items(layout, content, OP)
    for owner in (None, "", "../up", "/etc", "~/x", "a/*", "a//b", "{state}", "a\nb"):
        widget = items.create("widget", "W", {"owner": owner})
        items.move(widget.id, "BUILD")
        under_review(layout, content, items.get(widget.id))
    for relative in ("up/x", "etc/x", "a/b", "x/y", ".testforge/notes.md"):
        assert not _denied(layout, content, relative), relative


def test_archived_items_raise_no_walls(content: Domain) -> None:
    from teaimforge.walls import _per_item  # noqa: PLC0415 - private by design

    live = Item("WID-0001", "widget", "W", "REVIEW", "p", "2026-12-01", {"owner": "a"})
    frozen = Item("WID-0002", "widget", "W", "REVIEW", "p", "2026-12-01", {"owner": "b"})
    frozen = Item(**{**frozen.__dict__, "archive_sha256": "0" * 64})
    found = list(_per_item(content, CONTENT, "{field:owner}/**", {i.id: i for i in (live, frozen)}))
    assert found == ["a/**"]


@pytest.mark.parametrize(
    ("wall", "message"),
    [
        (Wall("w", ("*",), read=("{owner}/x",), about=("widget",)), "unknown placeholder"),
        (Wall("w", ("*",), read=("{field:owner}/x",)), "needs the item types in about"),
        (Wall("w", ("*",), read=("{field:color}/x",), about=("widget",)), "no field 'color'"),
        (Wall("w", ("*",), read=("{parent}/x",), about=("gizmo",)), "gizmo has no parent"),
        (Wall("w", ("*",), read=("{field:owner}",), about=("sprocket",)), "unknown item types"),
    ],
)
def test_bad_content_walls(domain: Domain, wall: Wall, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        Domain(**{**domain.__dict__, "walls": (wall,)})


def test_the_hook_refuses_large_files_in_the_state_folder(layout: Layout, domain: Domain) -> None:
    config = layout.config.read_text(encoding="utf-8")
    layout.config.write_text(config + "limits:\n  state_file_mb: 1\n", encoding="utf-8")
    big = "x" * (1024 * 1024 + 1)

    def write(path: str, content: str) -> str | None:
        doc = hook_input(layout, "Write", "developer", file_path=path, content=content)
        return lane_guard_hook(domain, doc).reason

    reason = write(".testforge/notes/dump.txt", big)
    assert reason is not None
    assert "over limits.state_file_mb (1)" in reason
    assert write(str(layout.state / "notes" / "dump.txt"), big) is not None
    assert write(".testforge/notes/small.txt", "x") is None
    assert write("src/fixture.bin", big) is None
    layout.config.write_text("schema: [broken\n", encoding="utf-8")
    assert write(".testforge/notes/dump.txt", big) is None  # the default, 5 MB
    assert write(".testforge/notes/dump.txt", "x" * (5 * 1024 * 1024 + 1)) is not None
    assert (
        lane_guard_hook(domain, hook_input(layout, "Write", "developer", file_path=1)).decision
        is None
    )
