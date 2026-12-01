# SPDX-License-Identifier: Apache-2.0
"""Read-only views assembled from the log, for ``show``.

These fold the log directly. An index (a later feature) can make them faster
without changing what they return.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .domain import Domain
from .errors import ExitCode, ForgeError
from .findings import Finding, fold_findings
from .gates import Gate, fold_gates
from .insights import Insight, fold_insights
from .items import Item, children_of, fold, parse_id


@dataclass(frozen=True)
class ItemView:
    """An item with everything recorded about it."""

    item: Item
    gates: tuple[Gate, ...]
    findings: tuple[Finding, ...]
    insights: tuple[Insight, ...]
    history: tuple[Mapping[str, Any], ...]  # state changes, oldest first
    children: tuple[Item, ...] = ()  # items naming this one as their parent

    def as_dict(self) -> dict[str, Any]:
        return {
            **self.item.as_dict(),
            "gates": [g.as_dict() for g in self.gates],
            "findings": [f.as_dict() for f in self.findings],
            "insights": [insight.as_dict() for insight in self.insights],
            "history": [dict(h) for h in self.history],
            "children": [{"id": c.id, "title": c.title, "state": c.state} for c in self.children],
        }


def describe_item(events: Iterable[Mapping[str, Any]], domain: Domain, item_id: str) -> ItemView:
    """Everything the log says about one item; NOT_FOUND if it has none."""
    parse_id(item_id)
    log = list(events)
    items = fold(log, domain)
    item = items.get(item_id)
    if item is None:
        raise ForgeError(ExitCode.NOT_FOUND, "item_not_found", f"no item {item_id}")
    history = tuple(
        {
            "ts": e["ts"],
            "actor": e["actor"],
            "from": e["data"].get("from"),
            "to": e["data"].get("to"),
            **({"gate": e["data"]["gate"]} if "gate" in e["data"] else {}),
            **({"note": e["data"]["note"]} if "note" in e["data"] else {}),
        }
        for e in log
        if e["type"] == "state" and e.get("item") == item_id
    )
    return ItemView(
        item=item,
        gates=tuple(g for g in fold_gates(log).values() if g.item == item_id),
        findings=tuple(f for f in fold_findings(log).values() if f.item == item_id),
        insights=tuple(x for x in fold_insights(log).values() if x.from_item == item_id),
        history=history,
        children=tuple(children_of(domain, items, item_id)),
    )
