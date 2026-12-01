# SPDX-License-Identifier: Apache-2.0
"""Lessons: what the team learned, tagged so later work can load it.

Any role can record a lesson. Lesson IDs are ``LESSON-<NNNN>``, allocated one
past the highest ever recorded and never reused. A lesson may name the item it
came from; its tags are how context loading finds it later.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .domain import Domain
from .errors import ExitCode, ForgeError
from .events import EventStore
from .identity import Identity
from .items import fold, format_id, parse_id
from .paths import Layout

PREFIX = "LESSON"
MAX_SUMMARY = 500
MAX_TAGS = 10

_TAG = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_LESSON_ID = re.compile(r"^LESSON-(\d{4,})$")


@dataclass(frozen=True)
class Lesson:
    """A lesson as the log describes it."""

    id: str
    summary: str
    tags: tuple[str, ...]
    actor: str
    recorded: str
    from_item: str | None = None

    def label(self) -> str:
        return f"{self.id} — {self.summary}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "summary": self.summary,
            "tags": list(self.tags),
            "actor": self.actor,
            "recorded": self.recorded,
            "from_item": self.from_item,
        }


def fold_lessons(events: Iterable[Mapping[str, Any]]) -> dict[str, Lesson]:
    """Every lesson, from the log."""
    lessons: dict[str, Lesson] = {}
    for event in events:
        data = event.get("data", {})
        if event["type"] == "lesson" and isinstance(data.get("lesson_id"), str):
            lessons[data["lesson_id"]] = Lesson(
                id=data["lesson_id"],
                summary=data.get("summary", ""),
                tags=tuple(data.get("tags", [])),
                actor=event["actor"],
                recorded=event["ts"],
                from_item=data.get("from_item"),
            )
    return lessons


def _next_id(lessons: Iterable[str]) -> str:
    numbers = [int(m.group(1)) for i in lessons if (m := _LESSON_ID.match(i))]
    return format_id(PREFIX, max(numbers, default=0) + 1)


def check_tags(tags: Sequence[str]) -> tuple[str, ...]:
    """Lower-case words joined by hyphens, at most 40 characters, at most 10 tags."""
    clean = tuple(dict.fromkeys(t.strip().lower() for t in tags if t.strip()))
    bad = [t for t in clean if not _TAG.match(t)]
    if bad or len(clean) > MAX_TAGS:
        raise ForgeError(
            ExitCode.USAGE,
            "invalid_tag",
            f"tags are lower-case words joined by hyphens, at most {MAX_TAGS}; "
            f"bad: {', '.join(bad) or 'too many'}",
        )
    return clean


@dataclass
class Lessons:
    """Record lessons as one pinned identity."""

    layout: Layout
    domain: Domain
    identity: Identity | None = None
    store: EventStore = field(init=False)

    def __post_init__(self) -> None:
        self.store = EventStore(self.layout, self.domain)

    def all(self) -> dict[str, Lesson]:
        return fold_lessons(self.store.events())

    def add(
        self, summary: str, *, from_item: str | None = None, tags: Sequence[str] = ()
    ) -> Lesson:
        """Write ``lesson``."""
        if self.identity is None:
            raise ForgeError(ExitCode.INTERNAL, "no_identity", "lesson writes need an identity")
        who = self.identity
        text = summary.strip()
        if not text or len(text) > MAX_SUMMARY:
            raise ForgeError(
                ExitCode.USAGE, "invalid_summary", f"a summary is 1-{MAX_SUMMARY} characters"
            )
        clean = check_tags(tags)
        if from_item is not None:
            parse_id(from_item)
        with self.store.transaction() as tx:
            events = list(tx.events())
            title = None
            if from_item is not None:
                item = fold(events, self.domain).get(from_item)
                if item is None:
                    raise ForgeError(ExitCode.NOT_FOUND, "item_not_found", f"no item {from_item}")
                title = item.title
            lesson_id = _next_id(fold_lessons(events))
            data: dict[str, Any] = {"lesson_id": lesson_id, "tags": list(clean), "summary": text}
            if from_item is not None:
                data["from_item"] = from_item
            event = tx.append(
                "lesson",
                actor=who.role,
                session=who.session,
                data=data,
                item=from_item,
                title=title,
            )
        return Lesson(lesson_id, text, clean, who.role, event["ts"], from_item)
