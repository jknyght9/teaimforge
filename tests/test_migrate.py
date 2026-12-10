# SPDX-License-Identifier: Apache-2.0
"""Migrations: read older records, and rewrite them once (FEAT-0014).

The core is at version 1 everywhere, so these tests invent a version 0:
events said ``role`` and ``kind`` for ``actor`` and ``type``; front-matter
said ``name`` for ``title``; ``config.yaml`` said ``name`` for ``project``.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
import yaml

from teaimforge.config import load_config
from teaimforge.domain import Domain, Migration
from teaimforge.errors import ExitCode, ForgeError
from teaimforge.events import GENESIS_PREV, EventStore, line_hash, serialize
from teaimforge.identity import Identity
from teaimforge.items import Items, fold, parse_item_file, split_front_matter
from teaimforge.migrate import Migrator
from teaimforge.paths import Layout
from teaimforge.upgrade import upgrade

OP = Identity("operator", "console")
ORCH = Identity("orchestrator", "s")
NOW = datetime(2026, 11, 23, 23, 0, tzinfo=UTC)


def _events_v0(event: dict[str, Any]) -> dict[str, Any]:
    event["actor"] = event.pop("role")
    event["type"] = event.pop("kind")
    return event


def _front_v0(front: dict[str, Any]) -> dict[str, Any]:
    front["title"] = front.pop("name")
    return front


def _config_v0(config: dict[str, Any]) -> dict[str, Any]:
    config["project"] = config.pop("name")
    return config


V0 = (
    Migration("events", 0, _events_v0, "role and kind became actor and type"),
    Migration("front_matter", 0, _front_v0, "name became title"),
    Migration("config", 0, _config_v0, "name became project"),
)


@pytest.fixture
def v0_domain(domain: Domain) -> Domain:
    return replace(domain, migrations=V0)


def refused(call: Any) -> ForgeError:
    with pytest.raises(ForgeError) as err:
        call()
    return err.value


def write_v0(layout: Layout, domain: Domain) -> dict[str, Any]:
    """Build a project at v1, then rewrite every record as v0. Returns the v1 fold."""
    items = Items(layout, domain, ORCH)
    first = items.create("widget", "Login form", {})
    items.move(first.id, "BUILD")
    second = items.create("widget", "Old idea", {})
    items.move(second.id, "ABANDONED", note="dropped")
    items.rename(first.id, "Sign-in form")
    store = EventStore(layout, domain)
    original = fold(store.events(), domain)
    prev = GENESIS_PREV
    lines = []
    for event in store.events():
        event["v"] = 0
        event["role"] = event.pop("actor")
        event["kind"] = event.pop("type")
        event["prev"] = prev
        line = serialize(event)
        lines.append(line)
        prev = line_hash(line)
    layout.events.write_bytes(b"".join(line + b"\n" for line in lines))
    for item in original.values():
        path = layout.state / item.path
        raw, body = split_front_matter(path.read_text(), str(path))
        raw["schema"] = 0
        raw["name"] = raw.pop("title")
        front = "".join(f"{k}: {json.dumps(v)}\n" for k, v in raw.items())
        path.write_text(f"---\n{front}---{body}", encoding="utf-8")
    layout.config.write_text('# my notes\nschema: 0\nname: "demo"\nautonomy: gated\n')
    return original


def test_old_records_are_read_as_current(layout: Layout, domain: Domain, v0_domain: Domain) -> None:
    original = write_v0(layout, domain)
    store = EventStore(layout, v0_domain)
    assert store.verify().ok
    assert fold(store.events(), v0_domain) == original
    assert load_config(layout, v0_domain).data["project"] == "demo"
    item = original["WID-0001"]
    values, _ = parse_item_file((layout.state / item.path).read_text(), v0_domain, "f")
    assert (values["schema"], values["title"]) == (1, "Sign-in form")


def test_without_a_migration_old_records_are_data_errors(layout: Layout, domain: Domain) -> None:
    write_v0(layout, domain)
    err = refused(lambda: list(EventStore(layout, domain).events()))
    assert (err.code, err.reason) == (ExitCode.DATA, "migration_missing")
    assert "line 1: events schema 0 is older than" in err.detail
    result = EventStore(layout, domain).verify()
    assert (result.ok, result.line) == (False, 1)
    assert "no migration to 1" in str(result.reason)
    assert refused(lambda: load_config(layout, domain)).reason == "migration_missing"


def test_plan_names_what_is_old(layout: Layout, domain: Domain, v0_domain: Domain) -> None:
    write_v0(layout, domain)
    plan = Migrator(layout, v0_domain).plan()
    assert plan.events == len(list(EventStore(layout, v0_domain).lines()))
    assert [i for i, _ in plan.items] == ["WID-0001", "WID-0002"]
    assert plan.config
    assert plan.as_dict()["oldest"] == {"events": 0, "front_matter": 0, "config": 0}
    assert plan.as_dict()["current"] == {"events": 2, "front_matter": 1, "config": 3}


def test_migrate_rewrites_everything_and_keeps_a_backup(
    layout: Layout, domain: Domain, v0_domain: Domain
) -> None:
    original = write_v0(layout, domain)
    before = {
        "events.jsonl": layout.events.read_bytes(),
        "config.yaml": layout.config.read_bytes(),
        **{i.path: (layout.state / i.path).read_bytes() for i in original.values()},
    }
    old_lines = layout.events.read_bytes().splitlines()
    old_ids = [json.loads(line)["id"] for line in old_lines]

    done = Migrator(layout, v0_domain, OP).run(now=NOW)

    assert done.backup == "migrations/20261123T230000000000Z"
    assert done.as_dict()["backup"] == done.backup
    backup = layout.state / done.backup
    for rel, data in before.items():
        assert (backup / rel).read_bytes() == data
        assert (backup / rel).stat().st_mode & 0o777 == 0o600
    # The current domain, with no migrations, now reads everything.
    store = EventStore(layout, domain)
    assert store.verify().ok
    events = list(store.events())
    assert [e["id"] for e in events[:-1]] == old_ids
    assert {e["v"] for e in events} == {2}
    assert fold(events, domain) == original
    last = events[-1]
    assert last["type"] == "migrated"
    assert last["actor"] == "operator"
    assert last["data"]["old_tip"] == line_hash(old_lines[-1])
    assert last["data"]["backup"] == done.backup
    assert last["data"]["items"] == ["WID-0001", "WID-0002"]
    for item in original.values():
        values, _ = parse_item_file((layout.state / item.path).read_text(), domain, "f")
        assert values["title"] == item.title
    text = layout.config.read_text()
    assert text.startswith("# Migrated by testforge migrate; the original, with its comments,\n")
    assert f"# is {done.backup}/config.yaml." in text
    assert load_config(layout, domain).data["project"] == "demo"
    assert yaml.safe_load(text)["schema"] == 3


def test_a_second_run_and_a_current_project_do_nothing(
    layout: Layout, domain: Domain, v0_domain: Domain
) -> None:
    fresh = Migrator(layout, domain, OP)
    assert fresh.plan().empty
    assert fresh.run().backup is None
    assert list(EventStore(layout, domain).events()) == []
    write_v0(layout, domain)
    Migrator(layout, v0_domain, OP).run(now=NOW)
    count = len(list(EventStore(layout, domain).lines()))
    again = Migrator(layout, domain, OP).run()
    assert (again.plan.empty, again.backup) == (True, None)
    assert len(list(EventStore(layout, domain).lines())) == count


def test_only_the_operator_migrates(layout: Layout, domain: Domain) -> None:
    for who in (ORCH, None):
        err = refused(lambda who=who: Migrator(layout, domain, who).run())
        assert (err.code, err.reason) == (ExitCode.REFUSED, "role_not_allowed")


def test_only_old_parts_are_touched(layout: Layout, domain: Domain, v0_domain: Domain) -> None:
    items = Items(layout, domain, ORCH)
    item = items.create("widget", "W", {})
    path = layout.state / item.path
    text = path.read_text().replace("schema: 1", "schema: 0").replace("title:", "name:")
    path.write_text(text)
    log = layout.events.read_bytes()
    done = Migrator(layout, v0_domain, OP).run(now=NOW)
    assert (done.plan.events, done.plan.config) == (0, False)
    backup = layout.state / str(done.backup)
    assert [p.relative_to(backup).as_posix() for p in backup.rglob("*") if p.is_file()] == [
        "active/WID-0001/spec.md"
    ]
    assert layout.events.read_bytes().startswith(log)
    assert parse_item_file(path.read_text(), domain, "f")[0]["title"] == "W"


def test_archived_rollups_and_missing_files_are_left_alone(layout: Layout, domain: Domain) -> None:
    from teaimforge.archive import Archiver  # noqa: PLC0415

    items = Items(layout, domain, ORCH)
    gone = items.create("widget", "Gone", {})
    (layout.state / gone.path).unlink()
    old = items.create("widget", "Old", {})
    items.move(old.id, "ABANDONED", note="no")
    Archiver(layout, domain, ORCH).archive(old.id)
    assert Migrator(layout, domain).plan().empty


def test_a_migration_that_breaks_the_envelope(layout: Layout, domain: Domain) -> None:
    def bad(event: dict[str, Any]) -> dict[str, Any]:
        event["actor"] = event.pop("role")
        event["type"] = event.pop("kind")
        event["data"] = "not an object"
        return event

    write_v0(layout, domain)
    broken = replace(domain, migrations=(Migration("events", 0, bad, "bad"), *V0[1:]))
    with pytest.raises(ForgeError) as err:
        Migrator(layout, broken, OP).run(now=NOW)
    assert (err.value.code, err.value.reason) == (ExitCode.DATA, "event_invalid")
    assert err.value.detail == "line 1: data must be an object"
    assert not (layout.state / "migrations").exists()


def test_an_event_keeps_its_identity_whatever_a_migration_returns(domain: Domain) -> None:
    def rewrites_everything(event: dict[str, Any]) -> dict[str, Any]:
        return {**event, "id": "evt_X", "ts": "now", "prev": "x"}

    sly = replace(domain, migrations=(Migration("events", 0, rewrites_everything, "sly"),))
    record = {"v": 0, "id": "evt_A", "ts": "then", "prev": "p", "kind": "created"}
    out = upgrade("events", record, sly, "here")
    assert out == {"v": 2, "id": "evt_A", "ts": "then", "prev": "p", "kind": "created"}
    assert record["v"] == 0
    assert upgrade("events", "not a record", sly, "here") == "not a record"
    assert upgrade("events", {"v": True}, sly, "here") == {"v": True}


def test_newer_records_say_to_upgrade(layout: Layout, domain: Domain) -> None:
    item = Items(layout, domain, ORCH).create("widget", "W", {})
    path = layout.state / item.path
    path.write_text(path.read_text().replace("schema: 1", "schema: 2"))
    err = refused(lambda: parse_item_file(path.read_text(), domain, "f"))
    assert "unsupported front-matter schema 2; upgrade to a newer release" in err.detail
    lines = layout.events.read_bytes().splitlines()
    event = json.loads(lines[0])
    event["v"] = 3
    layout.events.write_bytes(serialize(event) + b"\n")
    err = refused(lambda: list(EventStore(layout, domain).events()))
    assert "unsupported event version 3; upgrade to a newer release" in err.detail


def test_corrupt_inputs_are_data_errors(layout: Layout, domain: Domain) -> None:
    layout.config.write_text("schema: [\n")
    assert refused(lambda: Migrator(layout, domain).plan()).reason == "config_parse"
    layout.events.write_bytes(b"{not json\n")
    assert refused(lambda: Migrator(layout, domain).plan()).reason == "event_invalid"


@pytest.mark.parametrize(
    ("migrations", "message"),
    [
        ((Migration("ledger", 0, dict, "x"),), "unknown kind 'ledger'"),
        (
            (Migration("events", 0, dict, "a"), Migration("events", 0, dict, "b")),
            "two events migrations from the same version",
        ),
        ((Migration("events", 1, dict, "x"),), "two events migrations from the same version"),
        ((Migration("front_matter", 1, dict, "x"),), r"front_matter steps \[1\] must run unbroken"),
        (
            (Migration("config", -1, dict, "x"),),
            r"config steps \[-1, 1, 2\] must run unbroken up to 3",
        ),
    ],
)
def test_migrations_must_form_a_chain(
    domain: Domain, migrations: tuple[Migration, ...], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        replace(domain, migrations=migrations)


# ------------------------------------------------- the core's own migration


def write_v1_lessons(layout: Layout, domain: Domain) -> None:
    """A log from before insights: two lessons, one naming an item, at event v1."""
    item = Items(layout, domain, ORCH).create("widget", "W", {})
    store = EventStore(layout, domain)
    created = next(iter(store.events()))
    prev, lines = GENESIS_PREV, []
    plain = {k: v for k, v in created.items() if k not in ("item", "title")}
    records = [
        {**created, "v": 1},
        {
            **plain,
            "v": 1,
            "id": "evt_01JD3Q9X7Z8M4N2P5R6S7T8V9W",
            "type": "lesson",
            "data": {"lesson_id": "LESSON-0001", "summary": "Check labels", "tags": ["ui"]},
        },
        {
            **created,
            "v": 1,
            "id": "evt_01JD3Q9X7Z8M4N2P5R6S7T8V9X",
            "type": "lesson",
            "data": {"lesson_id": "LESSON-0002", "summary": "Ask early", "from_item": item.id},
        },
    ]
    for record in records:
        record["prev"] = prev
        line = serialize(record)
        lines.append(line)
        prev = line_hash(line)
    layout.events.write_bytes(b"".join(line + b"\n" for line in lines))
    (layout.state / "lessons").mkdir()
    (layout.state / "lessons" / "LESSONS.md").write_text("# Lessons\n")


def test_old_lessons_read_as_insights(layout: Layout, domain: Domain) -> None:
    from teaimforge.insights import Insights  # noqa: PLC0415

    write_v1_lessons(layout, domain)
    found = Insights(layout, domain).all()
    assert sorted(found) == ["INSIGHT-0001", "INSIGHT-0002"]
    assert found["INSIGHT-0002"].from_item == "WID-0001"
    assert found["INSIGHT-0001"].tags == ("ui",)
    added = Insights(layout, domain, ORCH).add("Next one")
    assert added.id == "INSIGHT-0003"


def test_migrate_turns_lessons_into_insights(layout: Layout, domain: Domain) -> None:
    write_v1_lessons(layout, domain)
    plan = Migrator(layout, domain).plan()
    assert (plan.events, plan.retired) == (3, ("lessons/LESSONS.md",))
    assert plan.as_dict()["retired"] == ["lessons/LESSONS.md"]
    done = Migrator(layout, domain, OP).run(now=NOW)
    backup = layout.state / str(done.backup)
    assert (backup / "lessons" / "LESSONS.md").read_text() == "# Lessons\n"
    assert not (layout.state / "lessons").exists()
    store = EventStore(layout, domain)
    assert store.verify().ok
    raw = [json.loads(line) for line in layout.events.read_bytes().splitlines()]
    assert [e["type"] for e in raw] == ["created", "insight", "insight", "migrated"]
    assert raw[1]["data"] == {
        "insight_id": "INSIGHT-0001",
        "summary": "Check labels",
        "tags": ["ui"],
    }
    assert {e["v"] for e in raw} == {2}
    assert Migrator(layout, domain).plan().empty


def test_a_retired_file_in_a_shared_folder_leaves_the_folder(
    layout: Layout, domain: Domain
) -> None:
    (layout.state / "lessons").mkdir()
    (layout.state / "lessons" / "LESSONS.md").write_text("x")
    (layout.state / "lessons" / "mine.md").write_text("kept")
    done = Migrator(layout, domain, OP).run(now=NOW)
    assert done.plan.retired == ("lessons/LESSONS.md",)
    assert (layout.state / "lessons" / "mine.md").read_text() == "kept"
