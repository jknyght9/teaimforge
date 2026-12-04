# SPDX-License-Identifier: Apache-2.0
"""Walls: what a role may not read or write, and the hook that enforces them.

The domain declares its walls (``Domain.walls``). This module answers two
questions, and records a ``wall_violation`` event whenever the answer is no:

* May this role read or write this path? (``path_denial``)
* May this role write items of this type through the CLI? (``item_denial``)

``lane_guard_hook`` applies the path check to Claude Code tool calls: Read,
Write, Edit, MultiEdit, NotebookEdit, Glob, Grep, and the paths a Bash command
names.

Limits: a search (Glob, Grep) started above a walled folder is not blocked,
and a Bash command can reach a path without naming it. Agent definitions keep
each role's tools narrow; this is the backstop, and it logs every attempt.
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .config import load_config
from .domain import ORCHESTRATOR, PLACEHOLDER, Domain, Wall, field_ref, names_item
from .errors import ExitCode, ForgeError
from .events import EventStore, Transaction
from .identity import HookDecision, Identity, pin_role
from .paths import Layout, find_root

if TYPE_CHECKING:
    from .items import Item
    from .runs import Counted

READ, WRITE = "read", "write"
_ITEM_GROUP = r"(?P<item>[A-Z]+-\d{4,})"
_PATH_TOOLS = {
    "Read": ("file_path", READ),
    "Write": ("file_path", WRITE),
    "Edit": ("file_path", WRITE),
    "MultiEdit": ("file_path", WRITE),
    "NotebookEdit": ("notebook_path", WRITE),
    "Glob": ("path", READ),
    "Grep": ("path", READ),
}


@dataclass(frozen=True)
class Denial:
    """Which wall said no, to what, and why."""

    wall: Wall
    action: str
    target: str

    def message(self) -> str:
        why = f": {self.wall.reason}" if self.wall.reason else ""
        return f"wall {self.wall.name} denies {self.action} of {self.target}{why}"


@lru_cache(maxsize=256)
def _compile(pattern: str, state_dir: str) -> re.Pattern[str]:
    text = pattern.replace("{state}", state_dir)
    out = []
    i = 0
    while i < len(text):
        if text.startswith("{item}", i):
            out.append(_ITEM_GROUP)
            i += len("{item}")
        elif text.startswith("**", i):
            out.append(".*")
            i += 2
        elif text[i] == "*":
            out.append("[^/]*")
            i += 1
        else:
            out.append(re.escape(text[i]))
            i += 1
    return re.compile("^" + "".join(out) + "$")


def _relative(layout: Layout, path: Path) -> str | None:
    """``path`` relative to the repository root, or ``None`` if it is outside."""
    try:
        return path.resolve().relative_to(layout.root.resolve()).as_posix()
    except ValueError:
        return None


def _home_relative(path: Path) -> str | None:
    try:
        return "~/" + path.resolve().relative_to(Path.home().resolve()).as_posix()
    except ValueError:
        return None


def path_denial(  # noqa: PLR0913 - who, what, where, and the log for item states
    domain: Domain,
    layout: Layout,
    role: str | None,
    *,
    action: str,
    path: Path,
    events: Iterable[Mapping[str, Any]] = (),
) -> Denial | None:
    """The wall that stops ``role`` doing ``action`` on ``path``, if any."""
    walls = [w for w in domain.all_walls if w.restricts(role)]
    if not walls:
        return None
    rel = _relative(layout, path)
    home = _home_relative(path)
    folded: dict[str, Item] | None = None

    def items() -> dict[str, Item]:
        nonlocal folded
        if folded is None:
            from .items import fold  # noqa: PLC0415 - items imports this module

            folded = fold(events, domain)
        return folded

    for wall in walls:
        patterns = wall.read if action == READ else wall.write
        for pattern in patterns:
            target = home if pattern.startswith("~/") else rel
            if target is None:
                continue
            if names_item(pattern):
                if any(
                    _compile(concrete, domain.state_dir).match(target)
                    for concrete in _per_item(domain, wall, pattern, items())
                ):
                    return Denial(wall, action, target)
                continue
            match = _compile(pattern, domain.state_dir).match(target)
            if not match:
                continue
            item = match.groupdict().get("item")
            if item and wall.while_states:
                found = items().get(item)
                if found is None or found.state not in wall.while_states:
                    continue
            return Denial(wall, action, target)
    return None


def _per_item(domain: Domain, wall: Wall, pattern: str, items: Mapping[str, Item]) -> Iterator[str]:
    """``pattern`` filled in for each live item the wall is about."""
    for item in items.values():
        if item.type not in wall.about or item.archived:
            continue
        if wall.while_states and item.state not in wall.while_states:
            continue
        parent = items.get(domain.parent_id(item.type, item.fields) or "")
        concrete = _fill(pattern, item, parent)
        if concrete is not None:
            yield concrete


def _fill(pattern: str, item: Item, parent: Item | None) -> str | None:
    """``pattern`` with this item's values, or ``None`` if one is missing or unsafe."""
    out: list[str] = []
    last = 0
    for match in PLACEHOLDER.finditer(pattern):
        name = match.group(1)
        value: object
        if name == "state":
            value = match.group(0)  # left for _compile
        elif name == "item":
            value = item.id
        elif name == "parent":
            value = parent.id if parent else None
        else:
            ref = field_ref(name)
            source = (parent if ref and ref[0] else item) if ref else None
            value = source.fields.get(ref[1]) if source and ref else None
            value = _safe_value(value)
        if not isinstance(value, str):
            return None
        out.append(pattern[last : match.start()])
        out.append(value)
        last = match.end()
    out.append(pattern[last:])
    return "".join(out)


def _safe_value(value: object) -> str | None:
    """A field value usable in a path pattern: plain, relative, no globs."""
    if not isinstance(value, str):
        return None
    text = value.rstrip("/")
    parts = text.split("/")
    if (
        not text
        or text.startswith(("/", "~"))
        or ".." in parts
        or "" in parts
        or any(ch in "*{}\\" or ord(ch) < 32 for ch in text)
    ):
        return None
    return text


def item_denial(domain: Domain, role: str | None, item_type: str, target: str) -> Denial | None:
    """The wall that stops ``role`` writing an item of ``item_type``, if any."""
    for wall in domain.all_walls:
        if item_type in wall.item_types and wall.restricts(role):
            return Denial(wall, WRITE, target)
    return None


def violation_data(denial: Denial, agent_type: str | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "wall": denial.wall.name,
        "action": denial.action,
        "attempted": denial.target,
        "denied": True,
    }
    if agent_type:
        data["agent_type"] = agent_type
    return data


def enforce_item_write(
    tx: Transaction, domain: Domain, who: Identity, item_type: str, target: str
) -> None:
    """Inside a store transaction: record and refuse a walled item write."""
    denial = item_denial(domain, who.role, item_type, target)
    if denial is None:
        return
    tx.append("wall_violation", actor=who.role, session=who.session, data=violation_data(denial))
    raise ForgeError(ExitCode.REFUSED, "wall", denial.message())


# ------------------------------------------------------------------ the hook


def _command_paths(command: str, cwd: Path) -> list[Path]:
    """Paths a Bash command names, best effort."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        tokens = command.split()
    paths = []
    for token in tokens:
        word = token.split("=", 1)[1] if re.match(r"^-{1,2}[\w-]+=", token) else token
        if "/" in word or word.startswith(".") or "." in word:
            expanded = Path(os.path.expanduser(word))
            paths.append(expanded if expanded.is_absolute() else cwd / expanded)
    return paths


def _targets(hook_input: Mapping[str, Any], cwd: Path) -> list[tuple[str, Path]]:
    tool = hook_input.get("tool_name")
    tool_input = hook_input.get("tool_input")
    if not isinstance(tool_input, Mapping):
        return []
    if tool in _PATH_TOOLS:
        key, action = _PATH_TOOLS[str(tool)]
        value = tool_input.get(key)
        if not isinstance(value, str) or not value:
            return [(action, cwd)] if tool in {"Glob", "Grep"} else []
        path = Path(os.path.expanduser(value))
        return [(action, path if path.is_absolute() else cwd / path)]
    if tool == "Bash" and isinstance(tool_input.get("command"), str):
        named = _command_paths(tool_input["command"], cwd)
        return [(a, p) for p in named for a in (READ, WRITE)]
    return []


def lane_guard_hook(domain: Domain, hook_input: Mapping[str, Any]) -> HookDecision:
    """Deny a tool call that crosses a wall, and record the attempt.

    While a run is open, every call is also counted against its budget; passing a
    budget adds a warning but never changes the decision.
    """
    cwd_text = hook_input.get("cwd")
    cwd = Path(cwd_text) if isinstance(cwd_text, str) and cwd_text else Path.cwd()
    try:
        layout = find_root(domain, start=cwd)
    except ForgeError:
        return HookDecision()  # not a project of this domain: nothing to guard
    decision = _guard(domain, layout, hook_input, cwd)
    counted = _count(domain, layout, hook_input)
    if counted.stop and decision.decision is None:
        decision = HookDecision("deny", counted.stop)
    return replace(decision, warning=counted.warning) if counted.warning else decision


def _count(domain: Domain, layout: Layout, hook_input: Mapping[str, Any]) -> Counted:
    from .runs import count_tool_call  # noqa: PLC0415 - runs imports items, which imports this

    session = hook_input.get("session_id")
    try:
        config = load_config(layout, domain).data
    except ForgeError:
        config = {}
    return count_tool_call(
        domain,
        layout,
        config,
        pin_role(domain, hook_input),
        session if isinstance(session, str) and session else "hook",
    )


def _guard(
    domain: Domain, layout: Layout, hook_input: Mapping[str, Any], cwd: Path
) -> HookDecision:
    targets = _targets(hook_input, cwd)
    if not targets:
        return HookDecision()
    role = pin_role(domain, hook_input)
    store = EventStore(layout, domain)
    events: Sequence[Mapping[str, Any]] = list(store.events())
    for action, path in targets:
        denial = path_denial(domain, layout, role, action=action, path=path, events=events)
        if denial is None:
            continue
        agent_type = hook_input.get("agent_type")
        session = hook_input.get("session_id")
        store.append(
            "wall_violation",
            actor=role or ORCHESTRATOR,
            session=session if isinstance(session, str) and session else "hook",
            data=violation_data(denial, agent_type if isinstance(agent_type, str) else None),
        )
        return HookDecision("deny", denial.message())
    too_large = _too_large(domain, layout, hook_input, cwd)
    if too_large:
        return HookDecision("deny", too_large)
    return HookDecision()


def _too_large(
    domain: Domain, layout: Layout, hook_input: Mapping[str, Any], cwd: Path
) -> str | None:
    """Why a Write into the state folder is refused for its size, if it is."""
    tool_input = hook_input.get("tool_input") or {}
    if hook_input.get("tool_name") != "Write" or not isinstance(tool_input, Mapping):
        return None
    target, content = tool_input.get("file_path"), tool_input.get("content")
    if not isinstance(target, str) or not isinstance(content, str):
        return None
    path = Path(target) if Path(target).is_absolute() else cwd / target
    try:
        path.resolve().relative_to(layout.state.resolve())
    except ValueError:
        return None
    try:
        limits = load_config(layout, domain).data.get("limits") or {}
    except ForgeError:
        limits = {}
    cap = int(limits.get("state_file_mb", 5))
    size = len(content.encode("utf-8"))
    if size <= cap * 1024 * 1024:
        return None
    return (
        f"{target} would be {size / 1024 / 1024:.1f} MB, over limits.state_file_mb ({cap}) "
        f"for {domain.state_dir}/; a file that large is content: put it in the product repository"
    )
