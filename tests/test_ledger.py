# SPDX-License-Identifier: Apache-2.0
"""The ledger: deterministic views of the log, and the staleness check."""

from __future__ import annotations

import pytest

from pluginforge.domain import Domain
from pluginforge.gates import Gates
from pluginforge.identity import Identity
from pluginforge.items import Items
from pluginforge.ledger import LEDGER_FILE, LESSONS_FILE, Ledger
from pluginforge.lessons import Lessons
from pluginforge.paths import Layout

OP = Identity("operator", "console")
ORCH = Identity("orchestrator", "s")


@pytest.fixture
def ledger(layout: Layout, domain: Domain) -> Ledger:
    return Ledger(layout, domain, "demo")


@pytest.fixture
def items(layout: Layout, domain: Domain) -> Items:
    return Items(layout, domain, OP)


def events(items: Items) -> list[dict[str, object]]:
    return list(items.store.events())


def test_an_empty_project(ledger: Ledger, items: Items) -> None:
    text = ledger.render(events(items))
    assert text[LEDGER_FILE].startswith("# Testforge ledger — demo\n")
    assert "## Needs you (0)\n\nNothing is waiting for a decision." in text[LEDGER_FILE]
    assert "## In progress (0)\n\nNone." in text[LEDGER_FILE]
    assert text[LESSONS_FILE].endswith("No lessons yet.\n")


def test_sections(ledger: Ledger, items: Items, layout: Layout, domain: Domain) -> None:
    planned = items.create("widget", "Planned | piped", {})
    building = items.create("widget", "Building", {})
    parked = items.create("widget", "Parked", {})
    dropped = items.create("widget", "Dropped", {})
    shipped = items.create("gizmo", "Shipped", {"priority": "high"})
    items.move(building.id, "BUILD")
    items.assign(building.id, "developer")
    items.move(parked.id, "PARKED", note="later")
    items.move(dropped.id, "ABANDONED", note="no")
    items.move(shipped.id, "SHIPPED")
    Gates(layout, domain, ORCH).open("PEER", building.id, "Peer review")
    Gates(layout, domain, ORCH).open("BUDGET", None, "More budget")
    text = ledger.render(events(items))[LEDGER_FILE]
    assert "## Needs you (2)" in text
    assert f"- {building.id}:PEER:1 — Peer review — on {building.id} — Building" in text
    assert "- BUDGET:1 — More budget (desk-only)" in text
    sections = {
        line[3:].split(" (")[0]: line for line in text.splitlines() if line.startswith("## ")
    }
    assert sections["In progress"] == "## In progress (1)"
    assert sections["Planned"] == "## Planned (1)"
    assert sections["Parked"] == "## Parked (1)"
    assert sections["Done"] == "## Done (1)"
    assert sections["Abandoned"] == "## Abandoned (1)"
    assert f"| {planned.id} | Planned \\| piped | widget | INTAKE |  |  |" in text
    assert f"| {building.id} | Building | widget | BUILD |  | developer |" in text


def test_lessons_by_tag(ledger: Ledger, items: Items, layout: Layout, domain: Domain) -> None:
    widget = items.create("widget", "W", {})
    lessons = Lessons(layout, domain, Identity("developer", "s"))
    lessons.add("Mask secrets", from_item=widget.id, tags=["logging", "security"])
    lessons.add("Pin images", tags=["containers"])
    text = ledger.render(events(items))[LESSONS_FILE]
    assert f"| LESSON-0001 | Mask secrets | logging, security | {widget.id} | developer |" in text
    assert "- **logging**: LESSON-0001" in text
    assert "- **containers**: LESSON-0002" in text


def test_write_and_check(ledger: Ledger, items: Items, layout: Layout) -> None:
    widget = items.create("widget", "W", {})
    assert ledger.stale(events(items)) == [LEDGER_FILE, LESSONS_FILE]
    assert ledger.write(events(items)) == [LEDGER_FILE, LESSONS_FILE]
    assert (layout.state / LESSONS_FILE).is_file()
    assert ledger.stale(events(items)) == []
    assert ledger.write(events(items)) == []
    items.move(widget.id, "BUILD")
    assert ledger.stale(events(items)) == [LEDGER_FILE]
    ledger.write(events(items))
    path = layout.state / LEDGER_FILE
    path.write_text(path.read_text() + "hand edit\n")
    assert ledger.stale(events(items)) == [LEDGER_FILE]


def test_the_same_log_gives_the_same_bytes(ledger: Ledger, items: Items) -> None:
    items.create("widget", "W", {})
    assert ledger.render(events(items)) == ledger.render(events(items))
