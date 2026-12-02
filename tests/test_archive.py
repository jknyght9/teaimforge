# SPDX-License-Identifier: Apache-2.0
"""Archive: roll a closed item up into one file, and keep it frozen."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest

from teaimforge.archive import Archiver, archive_path, kept_dir
from teaimforge.domain import Domain
from teaimforge.errors import ExitCode, ForgeError
from teaimforge.findings import Findings
from teaimforge.gates import Gates
from teaimforge.identity import Identity
from teaimforge.index import Index
from teaimforge.insights import Insights
from teaimforge.items import Item, Items, parse_item_file
from teaimforge.ledger import LEDGER_FILE, Ledger
from teaimforge.paths import Layout
from teaimforge.views import describe_item

OP = Identity("operator", "console")
ORCH = Identity("orchestrator", "s")


def refused(call: Any) -> ForgeError:
    with pytest.raises(ForgeError) as err:
        call()
    return err.value


@pytest.fixture
def items(layout: Layout, domain: Domain) -> Items:
    return Items(layout, domain, ORCH)


@pytest.fixture
def archiver(layout: Layout, domain: Domain) -> Archiver:
    return Archiver(layout, domain, ORCH)


def finished(items: Items, layout: Layout, domain: Domain, title: str = "Login form") -> Item:
    """A widget taken all the way to DONE, with a finding and an insight on the way."""
    item = items.create("widget", title, {})
    items.move(item.id, "BUILD")
    items.store.append("widget_made", actor="developer", session="s", item=item.id, title=title)
    findings = Findings(layout, domain, Identity("developer", "d"))
    finding = findings.add(item.id, "low", "Label | misaligned")
    findings.resolve(finding.id, "fixed")
    items.move(item.id, "REVIEW")
    gate = Gates(layout, domain, ORCH).open("G2", item.id, "Ready to ship")
    Gates(layout, domain, OP).rule(gate.id, "accept", channel="console")
    Insights(layout, domain, ORCH).add("Check labels early", from_item=item.id)
    moved, _ = items.move(item.id, "DONE")
    return moved


def test_archive_rolls_up_and_removes_the_folder(
    items: Items, archiver: Archiver, layout: Layout, domain: Domain
) -> None:
    item = finished(items, layout, domain)
    folder = layout.state / "active" / item.id
    (folder / "notes").mkdir()
    (folder / "notes" / "dev.md").write_text("tried ```fences``` here", encoding="utf-8")
    (folder / "plan.md").write_text("# Plan\n", encoding="utf-8")
    done = archiver.archive(item.id)
    assert done.previous_state == "DONE"
    assert done.item.state == "ARCHIVED"
    assert done.item.path == archive_path(item.id)
    assert done.removed == f"active/{item.id}"
    assert done.files == ("spec.md", "notes/dev.md", "plan.md")
    assert not folder.exists()
    rollup = layout.state / archive_path(item.id)
    text = rollup.read_text(encoding="utf-8")
    front, body = parse_item_file(text, domain, str(rollup))
    assert front["state"] == "ARCHIVED"
    assert front["title"] == "Login form"
    assert f"# {item.id} — Login form" in body
    assert "| REVIEW | DONE |" in body
    assert "| orchestrator | DONE | ARCHIVED |" in body
    assert f"- {item.id}:G2:1 — Ready to ship" in body
    assert "Label | misaligned" in body
    assert "Check labels early" in body
    assert "### notes/dev.md\n\n````text\ntried ```fences``` here\n````" in body
    last = list(items.store.events())[-1]
    assert last["data"]["sha256"] == hashlib.sha256(rollup.read_bytes()).hexdigest()
    assert last["data"]["was"] == f"active/{item.id}/spec.md"
    assert done.as_dict()["previous_state"] == "DONE"


def test_abandoned_items_archive_too(items: Items, archiver: Archiver) -> None:
    item = items.create("widget", "Dropped", {})
    items.move(item.id, "ABANDONED", note="not needed")
    assert archiver.archive(item.id).previous_state == "ABANDONED"


def test_open_items_are_refused(items: Items, archiver: Archiver, layout: Layout) -> None:
    item = items.create("widget", "Still going", {})
    items.move(item.id, "BUILD")
    err = refused(lambda: archiver.archive(item.id))
    assert err.code == ExitCode.REFUSED
    assert err.reason == "not_archivable"
    assert "is BUILD; a widget is archived from ABANDONED or DONE" in err.detail
    assert (layout.state / item.path).is_file()


def test_a_workflow_without_archive(layout: Layout, domain: Domain) -> None:
    gizmo = Items(layout, domain, OP).create("gizmo", "G", {"priority": "high"})
    Items(layout, domain, OP).move(gizmo.id, "SHIPPED")
    err = refused(lambda: Archiver(layout, domain, OP).archive(gizmo.id))
    assert err.reason == "not_archivable"
    assert "archived from no state" in err.detail


def test_who_may_archive(items: Items, layout: Layout, domain: Domain) -> None:
    item = items.create("widget", "W", {})
    items.move(item.id, "ABANDONED", note="no")
    err = refused(lambda: Archiver(layout, domain, Identity("verifier", "v")).archive(item.id))
    assert err.reason == "role_not_allowed"
    assert "orchestrator, operator, developer" in err.detail
    assert Archiver(layout, domain, Identity("developer", "d")).archive(item.id)


def test_walls_still_apply(layout: Layout, domain: Domain) -> None:
    gizmo = Items(layout, domain, OP).create("gizmo", "G", {})
    err = refused(lambda: Archiver(layout, domain, ORCH).archive(gizmo.id))
    assert err.reason == "wall"


def test_archived_items_are_frozen(
    items: Items, archiver: Archiver, layout: Layout, domain: Domain
) -> None:
    item = items.create("widget", "W", {})
    items.move(item.id, "ABANDONED", note="no")
    archiver.archive(item.id)
    assert refused(lambda: items.rename(item.id, "New")).reason == "item_archived"
    assert refused(lambda: items.assign(item.id, "developer")).reason == "item_archived"
    gates = Gates(layout, domain, ORCH)
    assert refused(lambda: gates.open("PEER", item.id, "Look")).reason == "item_archived"
    assert refused(lambda: items.move(item.id, "DONE")).code == ExitCode.REFUSED
    again = refused(lambda: archiver.archive(item.id))
    assert (again.code, again.reason) == (ExitCode.USAGE, "already_archived")


def test_unknown_item(archiver: Archiver) -> None:
    assert refused(lambda: archiver.archive("WID-0099")).reason == "item_not_found"


def test_links_are_refused(
    items: Items, archiver: Archiver, layout: Layout, tmp_path: Path
) -> None:
    item = items.create("widget", "W", {})
    items.move(item.id, "ABANDONED", note="no")
    folder = layout.state / "active" / item.id
    secret = tmp_path / "secret.txt"
    secret.write_text("key", encoding="utf-8")
    (folder / "link.txt").symlink_to(secret)
    err = refused(lambda: archiver.archive(item.id))
    assert (err.code, err.reason) == (ExitCode.DATA, "archive_link")
    assert folder.is_dir()
    assert not (layout.state / archive_path(item.id)).exists()


PNG = b"\x89PNG\r\n\x1a\n\xff\xfe" + bytes(range(256))


def test_other_files_are_kept_beside_the_rollup(
    items: Items, archiver: Archiver, layout: Layout, domain: Domain
) -> None:
    item = items.create("widget", "W", {})
    items.move(item.id, "ABANDONED", note="no")
    folder = layout.state / "active" / item.id
    (folder / "evidence").mkdir()
    (folder / "evidence" / "shot.png").write_bytes(PNG)
    done = archiver.archive(item.id)
    assert done.kept == ("evidence/shot.png",)
    assert done.as_dict()["kept"] == ["evidence/shot.png"]
    kept = layout.state / kept_dir(item.id) / "evidence" / "shot.png"
    assert kept.read_bytes() == PNG
    text = (layout.state / archive_path(item.id)).read_text(encoding="utf-8")
    digest = hashlib.sha256(PNG).hexdigest()
    line = (
        f"Kept beside this file: `{kept_dir(item.id)}/evidence/shot.png`, "
        f"{len(PNG)} bytes, SHA-256 `{digest}`."
    )
    assert line in text
    assert not (layout.state / "archive" / f".{item.id}.files.tmp").exists()
    assert Index(layout, domain).reindex().archives_damaged == ()
    kept.write_bytes(PNG + b"!")
    assert Index(layout, domain).reindex().archives_damaged == (item.id,)
    kept.unlink()
    assert Index(layout, domain).reindex().archives_damaged == (item.id,)


def test_an_interrupted_run_with_kept_files(
    items: Items, archiver: Archiver, layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = items.create("widget", "W", {})
    items.move(item.id, "ABANDONED", note="no")
    folder = layout.state / "active" / item.id
    (folder / "shot.png").write_bytes(PNG)
    stale = layout.state / kept_dir(item.id)
    stale.mkdir(parents=True)
    (stale / "old.bin").write_bytes(b"\xff")  # an earlier run died before the log
    monkeypatch.setattr(Archiver, "_remove", lambda self, removed: None)
    archiver.archive(item.id)
    monkeypatch.undo()
    assert not (stale / "old.bin").exists()
    (stale / "shot.png").write_bytes(b"tampered")
    err = refused(lambda: archiver.archive(item.id))
    assert (err.code, err.reason) == (ExitCode.DATA, "archive_altered")
    assert folder.is_dir()
    (stale / "shot.png").write_bytes(PNG)
    assert archiver.archive(item.id).finished
    assert not folder.exists()


def test_files_over_the_size_limit_are_refused(layout: Layout, domain: Domain) -> None:
    config = {"limits": {"state_file_mb": 1}}
    items = Items(layout, domain, ORCH, config)
    item = items.create("widget", "W", {})
    items.move(item.id, "ABANDONED", note="no")
    big = layout.state / "active" / item.id / "disk.img"
    big.write_bytes(b"\0" * (1024 * 1024 + 1))
    err = refused(lambda: Archiver(layout, domain, ORCH, config).archive(item.id))
    assert (err.code, err.reason) == (ExitCode.DATA, "archive_too_large")
    assert f"active/{item.id}/disk.img is 1.0 MB" in err.detail
    big.write_bytes(b"\xff" * 1024)
    assert Archiver(layout, domain, ORCH, config).archive(item.id).kept == ("disk.img",)


def test_a_missing_folder(items: Items, archiver: Archiver, layout: Layout) -> None:
    item = items.create("widget", "W", {})
    items.move(item.id, "ABANDONED", note="no")
    (layout.state / item.path).unlink()
    (layout.state / item.path).parent.rmdir()
    assert refused(lambda: archiver.archive(item.id)).reason == "item_file_missing"


def test_an_interrupted_run_is_finished(
    items: Items, archiver: Archiver, layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = items.create("widget", "W", {})
    items.move(item.id, "ABANDONED", note="no")
    monkeypatch.setattr(Archiver, "_remove", lambda self, removed: None)
    archiver.archive(item.id)
    monkeypatch.undo()
    folder = layout.state / "active" / item.id
    assert folder.is_dir()
    done = archiver.archive(item.id)
    assert done.finished
    assert done.previous_state == "ABANDONED"
    assert not folder.exists()


def test_an_altered_rollup_keeps_the_folder(
    items: Items, archiver: Archiver, layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = items.create("widget", "W", {})
    items.move(item.id, "ABANDONED", note="no")
    monkeypatch.setattr(Archiver, "_remove", lambda self, removed: None)
    archiver.archive(item.id)
    monkeypatch.undo()
    rollup = layout.state / archive_path(item.id)
    rollup.write_text(rollup.read_text() + "edited\n", encoding="utf-8")
    err = refused(lambda: archiver.archive(item.id))
    assert (err.code, err.reason) == (ExitCode.DATA, "archive_altered")
    assert (layout.state / "active" / item.id).is_dir()


def test_single_file_items(layout: Layout, domain: Domain) -> None:
    from dataclasses import replace  # noqa: PLC0415 - one test needs a variant domain

    from teaimforge.domain import ItemType  # noqa: PLC0415

    flat = replace(
        domain,
        item_types=(ItemType("widget", "WID", path="widgets/{id}.md"), *domain.item_types[1:]),
    )
    items = Items(layout, flat, ORCH)
    item = items.create("widget", "Flat", {})
    items.move(item.id, "ABANDONED", note="no")
    done = Archiver(layout, flat, ORCH).archive(item.id)
    assert done.removed == f"widgets/{item.id}.md"
    assert done.files == (f"{item.id}.md",)
    assert (layout.state / "widgets").is_dir()
    assert not (layout.state / "widgets" / f"{item.id}.md").exists()


def test_index_show_and_ledger(
    items: Items, archiver: Archiver, layout: Layout, domain: Domain
) -> None:
    item = finished(items, layout, domain)
    archiver.archive(item.id)
    index = Index(layout, domain)
    [listed] = index.items()
    assert listed.archived
    assert listed.path == archive_path(item.id)
    assert index.items(open_only=True) == []
    view = describe_item(items.store.events(), domain, item.id)
    assert view.history[-1]["to"] == "ARCHIVED"
    text = Ledger(layout, domain, "demo").render(items.store.events())[LEDGER_FILE]
    assert "## Done (0)" in text
    assert "## Archived (1)\n\n1 rolled up under `archive/`" in text


def test_reindex_reports_but_never_rewrites_rollups(
    items: Items, archiver: Archiver, layout: Layout
) -> None:
    item = items.create("widget", "W", {})
    items.move(item.id, "ABANDONED", note="no")
    archiver.archive(item.id)
    index = Index(layout, items.domain)
    assert index.reindex().archives_damaged == ()
    rollup = layout.state / archive_path(item.id)
    rollup.write_text("tampered", encoding="utf-8")
    assert index.reindex().archives_damaged == (item.id,)
    assert rollup.read_text() == "tampered"
    rollup.unlink()
    assert index.reindex().archives_damaged == (item.id,)
    assert not rollup.exists()


def test_archivers_must_be_roles(domain: Domain) -> None:
    from dataclasses import replace  # noqa: PLC0415

    with pytest.raises(ValueError, match="archivers: not domain roles: nobody"):
        replace(domain, archivers=("nobody",))
