# SPDX-License-Identifier: Apache-2.0
"""Parent links: a widget may sit in a gizmo's box."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import Any

import pytest

from teaimforge.archive import Archiver
from teaimforge.domain import Domain, ItemType, Parent
from teaimforge.errors import ExitCode, ForgeError
from teaimforge.events import EventStore
from teaimforge.identity import Identity
from teaimforge.index import Index
from teaimforge.items import Item, Items, children_of, fold
from teaimforge.ledger import LEDGER_FILE, Ledger
from teaimforge.paths import Layout
from teaimforge.views import describe_item
from teaimforge.workflow import BUILTIN_CHECKS, CheckContext

OP = Identity("operator", "console")


def refused(call: Any) -> ForgeError:
    with pytest.raises(ForgeError) as err:
        call()
    return err.value


@pytest.fixture
def items(layout: Layout, domain: Domain) -> Items:
    return Items(layout, domain, OP)


def test_the_domain_knows_its_parents(domain: Domain) -> None:
    assert domain.parent_fields == ("box",)
    assert domain.parent_title == "Box"
    assert domain.parent_id("widget", {"box": "GIZ-0001"}) == "GIZ-0001"
    assert domain.parent_id("widget", {"box": ""}) is None
    assert domain.parent_id("gizmo", {"box": "GIZ-0001"}) is None
    assert domain.parent_id("sprocket", {}) is None
    assert Parent("epic", ("epic",), label="Theme").title == "Theme"


def test_several_parent_labels_share_one_column(domain: Domain) -> None:
    two = replace(
        domain,
        item_types=(
            ItemType("widget", "WID", parent=Parent("box", ("gizmo",))),
            replace(domain.item_types[1], parent=Parent("owner", ("widget",))),
        ),
    )
    assert two.parent_fields == ("box", "owner")
    assert two.parent_title == "Parent"


@pytest.mark.parametrize(
    ("parent", "message"),
    [
        (Parent("colour", ("gizmo",)), "parent field 'colour' is not in item_schema"),
        (Parent("box", ("sprocket",)), "parent types not item types: sprocket"),
        (Parent("box", ()), r"parent types not item types: \(none\)"),
    ],
)
def test_a_parent_must_make_sense(domain: Domain, parent: Parent, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        replace(domain, item_types=(ItemType("widget", "WID", parent=parent),))


def test_creating_a_child_checks_its_parent(items: Items, layout: Layout, domain: Domain) -> None:
    box = items.create("gizmo", "Box", {})
    child = items.create("widget", "In the box", {"box": box.id})
    assert child.fields["box"] == box.id
    assert items.create("widget", "Loose", {}).fields.get("box") is None
    err = refused(lambda: items.create("widget", "W", {"box": "GIZ-0099"}))
    assert (err.code, err.reason) == (ExitCode.NOT_FOUND, "item_not_found")
    err = refused(lambda: items.create("widget", "W", {"box": child.id}))
    assert (err.code, err.reason) == (ExitCode.USAGE, "parent_type")
    assert err.detail == (
        "WID-0001 — In the box is of type widget; the box of widget items must be of type gizmo"
    )
    assert refused(lambda: items.create("widget", "W", {"box": "nonsense"})).code == ExitCode.USAGE


def test_a_required_parent(items: Items, layout: Layout, domain: Domain) -> None:
    strict = replace(
        domain,
        item_types=(
            ItemType("widget", "WID", parent=Parent("box", ("gizmo",), required=True)),
            *domain.item_types[1:],
        ),
    )
    err = refused(lambda: Items(layout, strict, OP).create("widget", "W", {}))
    assert (err.reason, err.detail) == (
        "parent_required",
        "box is required for widget items (of type gizmo)",
    )


def test_an_archived_parent_takes_no_children(items: Items, layout: Layout, domain: Domain) -> None:
    gizmos = replace(
        domain,
        item_types=(
            ItemType("widget", "WID", parent=Parent("box", ("widget",))),
            *domain.item_types[1:],
        ),
    )
    flat = Items(layout, gizmos, OP)
    old = flat.create("widget", "Old", {})
    flat.move(old.id, "ABANDONED", note="no")
    Archiver(layout, gizmos, OP).archive(old.id)
    assert refused(lambda: flat.create("widget", "W", {"box": old.id})).reason == "item_archived"


def test_children_in_the_index_show_and_ledger(
    items: Items, layout: Layout, domain: Domain
) -> None:
    box = items.create("gizmo", "Box", {})
    first = items.create("widget", "First", {"box": box.id})
    items.create("widget", "Loose", {})
    second = items.create("widget", "Second", {"box": box.id})
    everything = fold(EventStore(layout, domain).events(), domain)
    assert [c.id for c in children_of(domain, everything, box.id)] == [first.id, second.id]
    index = Index(layout, domain)
    assert [i.id for i in index.items(parent=box.id)] == [first.id, second.id]
    assert index.items(parent=first.id) == []
    view = describe_item(EventStore(layout, domain).events(), domain, box.id)
    assert [c.id for c in view.children] == [first.id, second.id]
    assert view.as_dict()["children"][0] == {"id": first.id, "title": "First", "state": "INTAKE"}
    text = Ledger(layout, domain, "demo").render(EventStore(layout, domain).events())[LEDGER_FILE]
    assert "| ID | Title | Type | State | Box | Assigned |" in text
    assert f"| {first.id} | First | widget | INTAKE | {box.id} |  |" in text


# ----------------------------------------------------------- children_in


def _context(domain: Domain, layout: Layout, item: Item) -> CheckContext:
    events = list(EventStore(layout, domain).events())
    current = fold(events, domain)[item.id]
    return CheckContext(
        item=current, events=events, config={}, today=date(2026, 1, 1), domain=domain
    )


def _check(domain: Domain, layout: Layout, item: Item, arg: str) -> tuple[bool, str]:
    outcome = BUILTIN_CHECKS["children_in"].test(_context(domain, layout, item), arg)
    return outcome.ok, outcome.why


def test_children_in(items: Items, layout: Layout, domain: Domain) -> None:
    box = items.create("gizmo", "Box", {})
    assert _check(domain, layout, box, "DONE") == (False, f"{box.id} has no children")
    assert _check(domain, layout, box, "DONE?") == (True, "")
    first = items.create("widget", "First", {"box": box.id})
    second = items.create("widget", "Second", {"box": box.id})
    assert _check(domain, layout, box, "DONE,ABANDONED") == (
        False,
        f"{first.id} is INTAKE, {second.id} is INTAKE",
    )
    items.move(first.id, "ABANDONED", note="no")
    items.move(second.id, "ABANDONED", note="no")
    assert _check(domain, layout, box, "DONE,ABANDONED") == (True, "")
    Archiver(layout, domain, OP).archive(first.id)
    assert _check(domain, layout, box, "DONE,ABANDONED") == (True, "")
    assert _check(domain, layout, box, "DONE") == (
        False,
        f"{first.id} is ABANDONED, {second.id} is ABANDONED",
    )


def test_children_in_summarizes_a_long_list(items: Items, layout: Layout, domain: Domain) -> None:
    box = items.create("gizmo", "Box", {})
    for n in range(5):
        items.create("widget", f"W{n}", {"box": box.id})
    ok, why = _check(domain, layout, box, "DONE")
    assert not ok
    assert str(why).endswith(" and 2 more")


def test_children_in_label_and_argument_checks(domain: Domain) -> None:
    check = BUILTIN_CHECKS["children_in"]
    assert check.label("DONE,ABANDONED") == "children DONE or ABANDONED"
    assert check.label("DONE?") == "children DONE (if any)"
    check.validate("DONE,ABANDONED?", domain)
    for bad in ("", "done", "DONE,", "?"):
        with pytest.raises(ValueError, match="needs states"):
            check.validate(bad, domain)
    flat = replace(domain, item_types=(ItemType("widget", "WID"), *domain.item_types[1:]))
    with pytest.raises(ValueError, match="no item type names a parent"):
        check.validate("DONE", flat)
