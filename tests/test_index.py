# SPDX-License-Identifier: Apache-2.0
"""The index: freshness, queries that equal a replay, and reindex repairs."""

from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import closing

import pytest

from teaimforge.domain import Domain
from teaimforge.errors import ForgeError
from teaimforge.identity import Identity
from teaimforge.index import Index, replay, require_type
from teaimforge.items import Items, parse_item_file
from teaimforge.paths import Layout

OP = Identity("operator", "console")


@pytest.fixture
def items(layout: Layout, domain: Domain) -> Items:
    return Items(layout, domain, OP)


@pytest.fixture
def index(layout: Layout, domain: Domain) -> Index:
    return Index(layout, domain)


def busy_log(items: Items) -> None:
    for n in range(12):
        items.create("widget", f"Widget {n}", {"tags": [f"t{n % 3}"]})
    items.create("gizmo", "Gizmo", {"priority": "high"})
    items.rename("WID-0003", "Renamed")
    items.move("WID-0004", "BUILD")
    items.move("WID-0005", "ABANDONED", note="dropped")
    items.assign("WID-0006", "developer", "build it")


def test_list_equals_a_replay_of_the_log(items: Items, index: Index) -> None:
    busy_log(items)
    from_index = [i.as_dict() for i in index.items()]
    from_log = [i.as_dict() for i in replay(items.store.events(), items.domain)]
    assert from_index == from_log
    ids = [i["id"] for i in from_index]
    assert ids[:2] == ["GIZ-0001", "WID-0001"]
    assert ids[-3:] == ["WID-0010", "WID-0011", "WID-0012"]


def test_an_empty_log(index: Index) -> None:
    assert index.items() == []
    assert index.is_fresh()


def test_the_index_follows_the_log(items: Items, index: Index) -> None:
    items.create("widget", "First", {})
    assert [i.title for i in index.items()] == ["First"]
    assert index.is_fresh()
    items.create("widget", "Second", {})
    assert not index.is_fresh()
    assert [i.title for i in index.items()] == ["First", "Second"]


@pytest.mark.parametrize("damage", ["delete", "garbage", "old schema"])
def test_a_missing_or_damaged_index_is_rebuilt(
    items: Items, index: Index, layout: Layout, damage: str
) -> None:
    items.create("widget", "W", {})
    index.ensure()
    if damage == "delete":
        layout.index.unlink()
    elif damage == "garbage":
        layout.index.write_bytes(b"not a database")
    else:
        with closing(sqlite3.connect(layout.index)) as db:
            db.execute("UPDATE meta SET value = '0' WHERE key = 'schema'")
            db.commit()
    assert not index.is_fresh()
    assert [i.id for i in index.items()] == ["WID-0001"]
    assert index.is_fresh()


def test_the_index_is_private(items: Items, index: Index, layout: Layout) -> None:
    items.create("widget", "W", {})
    index.rebuild()
    assert stat.S_IMODE(os.stat(layout.index).st_mode) == 0o600
    assert [p.name for p in layout.state.iterdir() if p.name.endswith(".tmp")] == []


def test_filters(items: Items, index: Index) -> None:
    busy_log(items)
    assert [i.id for i in index.items(type_name="gizmo")] == ["GIZ-0001"]
    assert [i.id for i in index.items(state="BUILD")] == ["WID-0004"]
    assert "WID-0005" not in [i.id for i in index.items(open_only=True)]
    assert len(index.items(open_only=True)) == 12
    assert index.items(type_name="widget", state="NEW") == []
    assert index.items(where={"epic": "EPIC-0001"}) == []
    require_type(index.domain, "widget")
    with pytest.raises(ForgeError) as err:
        require_type(index.domain, "sprocket")
    assert err.value.reason == "unknown_type"


def test_reindex_makes_files_agree_with_the_log(items: Items, index: Index, layout: Layout) -> None:
    first = items.create("widget", "First", {"tags": ["x"]})
    second = items.create("widget", "Second", {})
    items.move(first.id, "BUILD")
    path = items.file(first)
    text = path.read_text().replace('state: "BUILD"', 'state: "DONE"')
    text = text.replace('title: "First"', 'title: "Hand edited"')
    path.write_text(text + "\nMy notes.\n")
    items.file(second).unlink()
    repair = index.reindex()
    assert (repair.states_fixed, repair.files_recreated) == ((first.id,), (second.id,))
    front, body = parse_item_file(path.read_text(), items.domain, "x")
    assert (front["state"], front["title"], front["tags"]) == ("BUILD", "First", ["x"])
    assert body.endswith("My notes.\n")
    front, body = parse_item_file(items.file(second).read_text(), items.domain, "x")
    assert (front["state"], front["priority"], front["tags"]) == ("INTAKE", "normal", [])
    assert body == "\n# WID-0002 — Second\n"
    assert index.reindex().states_fixed == ()
