# SPDX-License-Identifier: Apache-2.0
"""Items: ID allocation, primary files and the events about them."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest
import yaml

from teaimforge.domain import Domain, ItemType
from teaimforge.errors import ExitCode, ForgeError
from teaimforge.events import EventStore
from teaimforge.identity import Identity
from teaimforge.items import (
    Items,
    check_title,
    fold,
    format_id,
    next_id,
    parse_id,
    parse_item_file,
    render_front_matter,
)
from teaimforge.paths import Layout
from teaimforge.schema import Field

DEV = Identity("developer", "s1")


@pytest.fixture
def items(layout: Layout, domain: Domain) -> Items:
    return Items(layout, domain, DEV)


# --- IDs and titles ----------------------------------------------------------------


def test_ids() -> None:
    assert format_id("FEAT", 7) == "FEAT-0007"
    assert format_id("FEAT", 10000) == "FEAT-10000"
    assert parse_id("FEAT-10000") == ("FEAT", 10000)
    for bad in ("FEAT-7", "feat-0007", "FEAT0007", "FE4T-0001"):
        with pytest.raises(ForgeError) as err:
            parse_id(bad)
        assert err.value.reason == "invalid_id"


def test_titles() -> None:
    assert check_title("  Cleanup UI panel ") == "Cleanup UI panel"
    assert check_title("x" * 80) == "x" * 80
    for bad in ("", "   ", "x" * 81, "two\nlines", "cr\rhere"):
        with pytest.raises(ForgeError) as err:
            check_title(bad)
        assert (err.value.code, err.value.reason) == (ExitCode.USAGE, "invalid_title")


def test_item_type_rules() -> None:
    cases: tuple[dict[str, Any], ...] = (
        {"name": "Widget", "prefix": "WID"},
        {"name": "widget", "prefix": "W1D"},
        {"name": "widget", "prefix": "WID", "path": "active/spec.md"},
        {"name": "widget", "prefix": "WID", "path": "/abs/{id}.md"},
        {"name": "widget", "prefix": "WID", "path": "../{id}.md"},
    )
    for kwargs in cases:
        with pytest.raises(ValueError, match="item"):
            ItemType(**kwargs)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"item_types": (ItemType("a", "A"), ItemType("a", "B"))}, "unique"),
        ({"item_types": (ItemType("a", "A"), ItemType("b", "A"))}, "unique"),
        ({"item_schema": {"title": Field("str")}}, "core front-matter"),
    ],
)
def test_domain_item_rules(kwargs: dict[str, object], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        Domain(name="x", title="X", state_dir=".x", env_prefix="X", **kwargs)  # type: ignore[arg-type]


# --- create ------------------------------------------------------------------------


def test_three_items_get_sequential_ids(items: Items) -> None:
    ids = [items.create("widget", f"W{i}", {}).id for i in range(3)]
    assert ids == ["WID-0001", "WID-0002", "WID-0003"]
    assert items.create("gizmo", "G", {}).id == "GIZ-0001"


def test_created_item_file_and_event(items: Items, layout: Layout, store: EventStore) -> None:
    item = items.create("widget", "Cleanup UI panel", {"tags": ["ui"], "owner": None})
    assert item.label() == "WID-0001 — Cleanup UI panel"
    path = layout.state / "active/WID-0001/spec.md"
    assert item.path == "active/WID-0001/spec.md"
    text = path.read_text()
    front, body = parse_item_file(text, items.domain, "spec.md")
    assert front == {
        "schema": 1,
        "id": "WID-0001",
        "title": "Cleanup UI panel",
        "type": "widget",
        "state": "INTAKE",
        "priority": "normal",
        "owner": None,
        "tags": ["ui"],
        "severity": None,
        "box": None,
        "created": item.created,
    }
    assert body == "\n# WID-0001 — Cleanup UI panel\n"
    assert list(front) == list(yaml.safe_load(text.split("---\n")[1]))
    (event,) = store.events()
    assert (event["type"], event["item"], event["title"]) == (
        "created",
        "WID-0001",
        "Cleanup UI panel",
    )
    assert event["actor"] == "developer"
    assert event["data"] == {
        "kind": "widget",
        "path": "active/WID-0001/spec.md",
        "priority": "normal",
        "tags": ["ui"],
    }


def test_type_with_its_own_path_and_initial_state(items: Items, layout: Layout) -> None:
    item = items.create("gizmo", "G", {"priority": "high"})
    assert item.state == "NEW"
    assert (layout.state / "gizmos/GIZ-0001/gizmo.md").is_file()
    assert items.get("GIZ-0001") == item


def test_tricky_titles_round_trip(items: Items) -> None:
    title = 'Fix "quotes": #12, {braces} & café — ok'
    item = items.create("widget", title, {})
    front, _ = parse_item_file(items.file(item).read_text(), items.domain, "x")
    assert front["title"] == title


@pytest.mark.parametrize(
    ("type_name", "fields", "reason"),
    [
        ("sprocket", {}, "unknown_type"),
        ("widget", {"priority": "urgent"}, "invalid_field"),
        ("widget", {"colour": "red"}, "invalid_field"),
        ("widget", {"tags": "ui"}, "invalid_field"),
    ],
)
def test_create_rejects_bad_input(
    items: Items, store: EventStore, type_name: str, fields: dict[str, object], reason: str
) -> None:
    with pytest.raises(ForgeError) as err:
        items.create(type_name, "T", fields)
    assert (err.value.code, err.value.reason) == (ExitCode.USAGE, reason)
    assert list(store.events()) == []


def test_create_refuses_to_overwrite_a_stray_file(items: Items, layout: Layout) -> None:
    stray = layout.state / "active/WID-0001/spec.md"
    stray.parent.mkdir(parents=True)
    stray.write_text("mine")
    with pytest.raises(ForgeError) as err:
        items.create("widget", "T", {})
    assert (err.value.code, err.value.reason) == (ExitCode.CONFLICT, "item_file_exists")
    assert stray.read_text() == "mine"


def test_writes_need_an_identity(layout: Layout, domain: Domain) -> None:
    with pytest.raises(ForgeError) as err:
        Items(layout, domain).create("widget", "T", {})
    assert err.value.code == ExitCode.INTERNAL


def test_concurrent_creates_never_share_an_id(layout: Layout, domain: Domain) -> None:
    script = textwrap.dedent(
        """
        import sys
        from pathlib import Path
        sys.path.insert(0, sys.argv[2])
        from conftest import TEST_DOMAIN
        from teaimforge.identity import Identity
        from teaimforge.items import Items
        from teaimforge.paths import Layout
        layout = Layout.at(Path(sys.argv[1]), TEST_DOMAIN)
        items = Items(layout, TEST_DOMAIN, Identity("verifier", "w"))
        items.store.lock_timeout = 60
        for i in range(3):
            items.create("widget", f"w{i}", {})
        """
    )
    tests = str(Path(__file__).parent)
    procs = [
        subprocess.Popen([sys.executable, "-c", script, str(layout.root), tests]) for _ in range(8)
    ]
    assert all(p.wait(timeout=120) == 0 for p in procs)
    ids = sorted(fold(EventStore(layout, domain).events(), domain))
    assert ids == [format_id("WID", n) for n in range(1, 25)]


# --- rename and assign -------------------------------------------------------------


def test_rename_updates_log_and_file_and_keeps_the_body(items: Items, store: EventStore) -> None:
    item = items.create("widget", "Old", {"tags": ["a"]})
    path = items.file(item)
    path.write_text(path.read_text() + "\nNotes the developer wrote.\n")
    renamed, old = items.rename(item.id, "  New title ")
    assert (renamed.title, old) == ("New title", "Old")
    front, body = parse_item_file(path.read_text(), items.domain, "x")
    assert front["title"] == "New title"
    assert front["tags"] == ["a"]
    assert body.endswith("Notes the developer wrote.\n")
    last = list(store.events())[-1]
    assert (last["type"], last["title"], last["data"]) == (
        "renamed",
        "New title",
        {"from": "Old", "to": "New title"},
    )
    assert items.get(item.id).title == "New title"


def test_rename_to_the_same_title_writes_nothing(items: Items, store: EventStore) -> None:
    item = items.create("widget", "Same", {})
    items.rename(item.id, "Same")
    assert len(list(store.events())) == 1


def test_rename_with_a_missing_file(items: Items) -> None:
    item = items.create("widget", "T", {})
    items.file(item).unlink()
    with pytest.raises(ForgeError) as err:
        items.rename(item.id, "U")
    assert (err.value.code, err.value.reason) == (ExitCode.DATA, "item_file_missing")


def test_assign(items: Items, store: EventStore) -> None:
    item = items.create("widget", "T", {})
    assert items.assign(item.id, "verifier", "check it").assignee == "verifier"
    assert items.get(item.id).assignee == "verifier"
    assert items.get(item.id).as_dict() == {
        "id": "WID-0001",
        "type": "widget",
        "title": "T",
        "state": "INTAKE",
        "path": "active/WID-0001/spec.md",
        "created": item.created,
        "assignee": "verifier",
        "priority": "normal",
        "tags": [],
    }
    last = list(store.events())[-1]
    assert (last["type"], last["data"]) == ("assigned", {"role": "verifier", "task": "check it"})
    items.assign(item.id, "developer")
    assert list(store.events())[-1]["data"] == {"role": "developer"}


@pytest.mark.parametrize("role", ["operator", "orchestrator", "ceo"])
def test_assign_takes_team_roles_only(items: Items, role: str) -> None:
    item = items.create("widget", "T", {})
    with pytest.raises(ForgeError) as err:
        items.assign(item.id, role)
    assert err.value.reason == "unknown_role"


@pytest.mark.parametrize(
    ("item_id", "code", "reason"),
    [("WID-0009", ExitCode.NOT_FOUND, "item_not_found"), ("nope", ExitCode.USAGE, "invalid_id")],
)
def test_missing_items(items: Items, item_id: str, code: ExitCode, reason: str) -> None:
    for call in (
        lambda: items.get(item_id),
        lambda: items.rename(item_id, "x"),
        lambda: items.assign(item_id, "developer"),
    ):
        with pytest.raises(ForgeError) as err:
            call()
        assert (err.value.code, err.value.reason) == (code, reason)


# --- folding and parsing -----------------------------------------------------------


def test_fold_follows_state_and_ignores_strays(domain: Domain) -> None:
    def ev(etype: str, item: str | None, **data: object) -> dict[str, object]:
        e: dict[str, object] = {"type": etype, "data": data, "ts": "2026-11-18T00:00:00.000Z"}
        if item:
            e["item"], e["title"] = item, "T"
        return e

    events = [
        ev("created", "WID-0001", kind="widget", path="p"),
        ev("created", "OLD-0001", kind="retired", path="q"),
        ev("state", "WID-0001", **{"from": "INTAKE", "to": "PLAN"}),
        ev("state", "WID-0404", **{"from": "INTAKE", "to": "PLAN"}),
        ev("insight", None, summary="x"),
    ]
    items = fold(events, domain)
    assert items["WID-0001"].state == "PLAN"
    assert items["OLD-0001"].state == "INTAKE"
    assert set(items) == {"WID-0001", "OLD-0001"}
    assert next_id(events, "WID") == "WID-0002"
    assert next_id(events, "GIZ") == "GIZ-0001"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("no fence\n", "no front-matter"),
        ("---\nid: x\n", "not closed"),
        ("---\n: : :\n---\n", "front_matter_invalid"),
        ("---\nschema: 1\n---\n", "is required"),
        ("---\n[1, 2]\n---\n", "must be a mapping"),
    ],
)
def test_parse_rejects_bad_files(domain: Domain, text: str, message: str) -> None:
    with pytest.raises(ForgeError) as err:
        parse_item_file(text, domain, "f.md")
    assert err.value.code == ExitCode.DATA
    assert message in err.value.detail or message == err.value.reason


def test_parse_rejects_unknown_keys_and_schemas(domain: Domain) -> None:
    good = {
        "schema": 1,
        "id": "WID-0001",
        "title": "T",
        "type": "widget",
        "state": "INTAKE",
        "created": "2026-11-18",
    }
    text = render_front_matter(good, domain)
    assert parse_item_file(text, domain, "f")[0]["priority"] == "normal"
    with pytest.raises(ForgeError, match="colour"):
        parse_item_file(text.replace("created", "colour: 1\ncreated"), domain, "f")
    with pytest.raises(ForgeError, match="unsupported"):
        parse_item_file(text.replace("schema: 1", "schema: 2"), domain, "f")


def test_failed_write_leaves_no_temp_file(
    items: Items, layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        items.create("widget", "T", {})
    folder = layout.state / "active/WID-0001"
    assert list(folder.iterdir()) == []
