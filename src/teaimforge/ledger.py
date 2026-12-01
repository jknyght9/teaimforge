# SPDX-License-Identifier: Apache-2.0
"""The ledger: readable views generated from the log.

``LEDGER.md`` shows what needs the operator, what is in progress, planned,
parked, done and abandoned. ``insights/INSIGHTS.md`` lists every insight by tag.
Both are generated, never edited: the same log always produces the same bytes
(nothing in them depends on the clock), so a check regenerates them in memory
and compares.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .domain import Domain
from .gates import Gate, fold_gates
from .index import replay
from .insights import Insight, fold_insights
from .items import Item, _write_atomic
from .paths import Layout
from .workflow import ABANDONED, PARKED

LEDGER_FILE = "LEDGER.md"
INSIGHTS_FILE = "insights/INSIGHTS.md"
_DASH = " \u2014 "


def _cell(text: object) -> str:
    """Text safe inside a Markdown table cell."""
    return str(text if text is not None else "").replace("|", "\\|").replace("\n", " ")


def _table(header: Sequence[str], rows: Sequence[Sequence[object]]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines.extend("| " + " | ".join(_cell(c) for c in row) + " |" for row in rows)
    return lines


@dataclass(frozen=True)
class Ledger:
    """The generated files for one project."""

    layout: Layout
    domain: Domain
    project: str

    def paths(self) -> dict[str, Path]:
        return {
            LEDGER_FILE: self.layout.state / LEDGER_FILE,
            INSIGHTS_FILE: self.layout.state / INSIGHTS_FILE,
        }

    def render(self, events: Iterable[Mapping[str, Any]]) -> dict[str, str]:
        """Both files' text, from the log."""
        log = list(events)
        items = list(replay(log, self.domain))
        gates = [g for g in fold_gates(log).values() if g.is_open]
        insights = list(fold_insights(log).values())
        return {
            LEDGER_FILE: self._ledger(items, gates),
            INSIGHTS_FILE: self._insights(insights),
        }

    def stale(self, events: Iterable[Mapping[str, Any]]) -> list[str]:
        """The generated files that are missing or differ from what the log says."""
        wanted = self.render(events)
        paths = self.paths()
        return [
            name
            for name, text in wanted.items()
            if not paths[name].is_file() or paths[name].read_text(encoding="utf-8") != text
        ]

    def write(self, events: Iterable[Mapping[str, Any]]) -> list[str]:
        """Regenerate both files. Returns the ones that changed."""
        wanted = self.render(events)
        changed = []
        for name, path in self.paths().items():
            if not path.is_file() or path.read_text(encoding="utf-8") != wanted[name]:
                _write_atomic(path, wanted[name])
                changed.append(name)
        return changed

    # ------------------------------------------------------------ LEDGER.md

    def _group(self, item: Item) -> str:
        if item.archived:
            return "archived"
        if item.state == PARKED:
            return "parked"
        if item.state == ABANDONED:
            return "abandoned"
        workflow = self.domain.workflows.get(item.type)
        if workflow is None:
            return "progress"
        if not workflow.is_open(item.state):
            return "done"
        return "planned" if item.state == workflow.initial else "progress"

    def _ledger(self, items: Sequence[Item], gates: Sequence[Gate]) -> str:
        titles = {i.id: i.title for i in items}
        lines = [
            f"# {self.domain.title} ledger \u2014 {self.project}",
            "",
            f"Generated from the event log by `{self.domain.name} ledger`. "
            "Do not edit: changes are overwritten.",
            "",
            f"## Needs you ({len(gates)})",
            "",
        ]
        if gates:
            for gate in gates:
                on = (
                    f"{_DASH}on {gate.item}{_DASH}{titles.get(gate.item, '?')}" if gate.item else ""
                )
                desk = " (desk-only)" if gate.desk_only else ""
                lines.append(f"- {gate.id}{_DASH}{gate.summary}{on}{desk}")
        else:
            lines.append("Nothing is waiting for a decision.")
        groups: dict[str, list[Item]] = {
            k: [] for k in ("progress", "planned", "parked", "done", "abandoned")
        }
        archived = 0
        for item in items:
            group = self._group(item)
            if group == "archived":
                archived += 1
            else:
                groups[group].append(item)
        headings = {
            "progress": "In progress",
            "planned": "Planned",
            "parked": "Parked",
            "done": "Done",
            "abandoned": "Abandoned",
        }
        for key, heading in headings.items():
            rows = groups[key]
            lines += ["", f"## {heading} ({len(rows)})", ""]
            if not rows:
                lines.append("None.")
                continue
            parent = self.domain.parent_title if self.domain.parent_fields else None
            header = ("ID", "Title", "Type", "State", *((parent,) if parent else ()), "Assigned")
            lines += _table(
                header,
                [
                    (
                        i.id,
                        i.title,
                        i.type,
                        i.state,
                        *((self.domain.parent_id(i.type, i.fields) or "",) if parent else ()),
                        i.assignee or "",
                    )
                    for i in rows
                ],
            )
        lines += ["", f"## Archived ({archived})", ""]
        lines.append(
            f"{archived} rolled up under `archive/`; `{self.domain.name} show <ID>` describes one."
            if archived
            else "None."
        )
        return "\n".join(lines) + "\n"

    # ------------------------------------------------------------ INSIGHTS.md

    def _insights(self, insights: Sequence[Insight]) -> str:
        lines = [
            f"# Insights \u2014 {self.project}",
            "",
            f"Generated from the event log by `{self.domain.name} ledger`. "
            "Do not edit: record insights with `insight add`.",
            "",
        ]
        if not insights:
            lines.append("No insights yet.")
            return "\n".join(lines) + "\n"
        lines += _table(
            ("ID", "Insight", "Tags", "From", "By"),
            [
                (x.id, x.summary, ", ".join(x.tags), x.from_item or "", x.actor)
                for x in sorted(insights, key=lambda x: x.id)
            ],
        )
        tags = sorted({t for x in insights for t in x.tags})
        if tags:
            lines += ["", "## By tag", ""]
            for tag in tags:
                ids = ", ".join(x.id for x in sorted(insights, key=lambda x: x.id) if tag in x.tags)
                lines.append(f"- **{tag}**: {ids}")
        return "\n".join(lines) + "\n"
