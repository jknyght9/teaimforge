# SPDX-License-Identifier: Apache-2.0
"""The append-only, hash-chained event log (FEAT-0002).

Rules (core contract, event log):

- One JSON object per line, UTF-8, ``\\n`` endings, no blank lines.
- Lines are never modified or removed; corrections are new events.
- Each line is at most 64 KiB.
- Writers hold an exclusive lock on ``.lock``, flush and fsync before releasing.
- ``prev`` is ``sha256:`` + the SHA-256 of the previous line's exact bytes
  (without its newline); for the first event, of the empty string.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .domain import Domain
from .errors import ExitCode, ForgeError
from .paths import Layout
from .secrets_check import find_secret
from .ulid import is_ulid, new_ulid
from .upgrade import upgrade
from .versions import EVENT_SCHEMA_VERSION

MAX_LINE_BYTES = 64 * 1024
DEFAULT_LOCK_TIMEOUT = 10.0

CORE_EVENT_TYPES: tuple[str, ...] = (
    "created",
    "renamed",
    "state",
    "assigned",
    "gate_opened",
    "gate_ruled",
    "finding",
    "finding_resolved",
    "insight",
    "msg",
    "msg_state",
    "check_run",
    "sync",
    "budget",
    "wall_violation",
    "agent_start",
    "agent_stop",
    "tool_use",
    "migrated",
    "backed_up",
    "restored",
    "run",
    "autonomy",
    "go",
    "escalation",
    "approval",
    "signal",
    "identity_rejected",
    "notified",
    "secret_rejected",
)

GENESIS_PREV = "sha256:" + hashlib.sha256(b"").hexdigest()

_TS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
_ROLE = re.compile(r"^[a-z][a-z-]*$")
_ITEM = re.compile(r"^[A-Z]+-\d{4,}$")
_PREV = re.compile(r"^sha256:[0-9a-f]{64}$")
_REQUIRED = ("v", "id", "ts", "type", "actor", "session", "data", "prev")
_OPTIONAL = ("item", "title")


def utc_timestamp(now: datetime | None = None) -> str:
    """RFC 3339 UTC with millisecond precision and ``Z``."""
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def line_hash(line: bytes) -> str:
    """The ``prev`` value for the event after ``line``."""
    return "sha256:" + hashlib.sha256(line).hexdigest()


def serialize(event: Mapping[str, Any]) -> bytes:
    """Canonical one-line encoding: sorted keys, no extra whitespace, UTF-8."""
    text = json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return text.encode("utf-8")


def check_envelope(
    event: Mapping[str, Any],
    known_types: tuple[str, ...] | None = None,
    known_roles: tuple[str, ...] | None = None,
) -> None:
    """Raise ``ValueError`` describing the first problem with ``event``.

    ``known_types`` is enforced for writes; readers pass ``None`` and accept
    unknown types (the contract says readers ignore types they do not know).
    """
    missing = [k for k in _REQUIRED if k not in event]
    if missing:
        raise ValueError(f"missing field {missing[0]!r}")
    extra = sorted(set(event) - set(_REQUIRED) - set(_OPTIONAL))
    if extra:
        raise ValueError(f"unknown field {extra[0]!r}")
    if event["v"] != EVENT_SCHEMA_VERSION or isinstance(event["v"], bool):
        newer = isinstance(event["v"], int) and event["v"] > EVENT_SCHEMA_VERSION
        hint = "; upgrade to a newer release" if newer else ""
        raise ValueError(f"unsupported event version {event['v']!r}{hint}")
    event_id = event["id"]
    if not (isinstance(event_id, str) and event_id.startswith("evt_") and is_ulid(event_id[4:])):
        raise ValueError(f"malformed id {event_id!r}")
    if not (isinstance(event["ts"], str) and _TS.match(event["ts"])):
        raise ValueError(f"malformed ts {event['ts']!r}")
    if not isinstance(event["type"], str) or not event["type"]:
        raise ValueError("type must be a non-empty string")
    if known_types is not None and event["type"] not in known_types:
        raise ValueError(f"unknown event type {event['type']!r}")
    if not (isinstance(event["actor"], str) and _ROLE.match(event["actor"])):
        raise ValueError(f"malformed actor {event['actor']!r}")
    if known_roles is not None and event["actor"] not in known_roles:
        raise ValueError(f"unknown actor {event['actor']!r}")
    if not isinstance(event["session"], str) or not event["session"]:
        raise ValueError("session must be a non-empty string")
    if not isinstance(event["data"], dict):
        raise ValueError("data must be an object")
    if not (isinstance(event["prev"], str) and _PREV.match(event["prev"])):
        raise ValueError(f"malformed prev {event['prev']!r}")
    if "item" in event:
        if not (isinstance(event["item"], str) and _ITEM.match(event["item"])):
            raise ValueError(f"malformed item {event['item']!r}")
        title = event.get("title")
        if not isinstance(title, str) or not 1 <= len(title) <= 80 or "\n" in title:
            raise ValueError("title is required with item and must be 1-80 characters, one line")
    elif "title" in event:
        raise ValueError("title is only allowed with item")


@dataclass(frozen=True)
class VerifyResult:
    """Outcome of checking the chain."""

    events: int
    ok: bool
    line: int | None = None
    reason: str | None = None


class EventStore:
    """Appends to and reads a domain's ``events.jsonl``."""

    def __init__(
        self, layout: Layout, domain: Domain, lock_timeout: float = DEFAULT_LOCK_TIMEOUT
    ) -> None:
        self.layout = layout
        self.domain = domain
        self.lock_timeout = lock_timeout
        self.known_types = CORE_EVENT_TYPES + tuple(
            t for t in domain.event_types if t not in CORE_EVENT_TYPES
        )

    # ---------------------------------------------------------------- writing

    def append(  # noqa: PLR0913 - mirrors the envelope's fields; all but the type are keywords
        self,
        event_type: str,
        *,
        actor: str,
        session: str,
        data: Mapping[str, Any] | None = None,
        item: str | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        """Validate and append one event. Returns the event as written."""
        with self._locked():
            return self._append_locked(
                event_type, actor=actor, session=session, data=data, item=item, title=title
            )

    @contextmanager
    def transaction(self) -> Iterator[Transaction]:
        """Hold the write lock across reads and appends, e.g. to allocate an ID.

        Nothing else can append until the block ends, so what the block read is
        still the end of the log when it appends.
        """
        with self._locked():
            yield Transaction(self)

    def _append_locked(  # noqa: PLR0913 - same fields as append
        self,
        event_type: str,
        *,
        actor: str,
        session: str,
        data: Mapping[str, Any] | None,
        item: str | None,
        title: str | None,
    ) -> dict[str, Any]:
        # The caller holds the lock.
        last = self._last_line()
        event: dict[str, Any] = {
            "v": EVENT_SCHEMA_VERSION,
            "id": "evt_" + new_ulid(),
            "ts": utc_timestamp(),
            "type": event_type,
            "actor": actor,
            "session": session,
            "data": dict(data or {}),
            "prev": GENESIS_PREV if last is None else line_hash(last),
        }
        if item is not None:
            event["item"] = item
            event["title"] = title
        elif title is not None:
            event["title"] = title
        try:
            check_envelope(event, self.known_types, self.domain.all_roles)
        except ValueError as exc:
            raise ForgeError(ExitCode.DATA, "event_invalid", str(exc)) from exc
        line = serialize(event)
        kind = find_secret(line.decode("utf-8"))
        if kind is not None:
            self._reject_secret(event, kind)
        if len(line) > MAX_LINE_BYTES:
            raise ForgeError(
                ExitCode.USAGE,
                "event_too_large",
                f"event is {len(line)} bytes; the limit is {MAX_LINE_BYTES}. "
                "Store large content in a file and reference its path.",
            )
        self._write(line)
        return event

    def _reject_secret(self, event: Mapping[str, Any], kind: str) -> None:
        """Record that a write held a secret (its kind, never its value), then refuse it."""
        # The caller holds the lock. The rejection carries only fixed strings and the
        # item's title when that is clean, so it cannot itself be refused.
        title = event.get("title")
        clean = isinstance(title, str) and find_secret(title) is None
        self._append_locked(
            "secret_rejected",
            actor=event["actor"],
            session=event["session"],
            data={"kind": kind, "event_type": event["type"]},
            item=event.get("item") if clean else None,
            title=title if clean else None,
        )
        raise ForgeError(
            ExitCode.REFUSED,
            "secret_in_record",
            f"this {event['type']} would put a secret ({kind}) in the record, which keeps it "
            "forever; nothing was written. Refer to where the secret is kept (the name of "
            "an environment variable, a vault path), never its value.",
        )

    def _write(self, line: bytes) -> None:
        fd = os.open(self.layout.events, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line + b"\n")
            os.fsync(fd)
        finally:
            os.close(fd)

    def _locked(self) -> _Lock:
        return _Lock(self.layout.lock, self.lock_timeout)

    def _last_line(self) -> bytes | None:
        """The last complete line, read from the end of the file."""
        path = self.layout.events
        if not path.exists() or path.stat().st_size == 0:
            return None
        with path.open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            block = 4096
            data = b""
            position = size
            while position > 0:
                step = min(block, position)
                position -= step
                handle.seek(position)
                data = handle.read(step) + data
                stripped = data[:-1] if data.endswith(b"\n") else data
                if b"\n" in stripped:
                    break
        if not data.endswith(b"\n"):
            raise ForgeError(
                ExitCode.DATA,
                "log_truncated",
                f"{path} does not end with a newline; the last write was interrupted. "
                "Run verify and restore from backup.",
            )
        body = data[:-1]
        return body.rsplit(b"\n", 1)[-1]

    def tip(self) -> tuple[int, str]:
        """``(size in bytes, hash of the last line)``: cheap proof the log has not changed."""
        path = self.layout.events
        size = path.stat().st_size if path.exists() else 0
        last = self._last_line()
        return size, GENESIS_PREV if last is None else line_hash(last)

    # ---------------------------------------------------------------- reading

    def lines(self) -> Iterator[tuple[int, bytes]]:
        """``(line_number, raw_bytes)`` for every line, streaming."""
        path = self.layout.events
        if not path.exists():
            return
        with path.open("rb") as handle:
            yield from enumerate(handle, start=1)

    def events(self) -> Iterator[dict[str, Any]]:
        """Every event, streaming. Malformed lines exit 5 (DATA)."""
        for number, raw in self.lines():
            if not raw.endswith(b"\n"):
                raise ForgeError(ExitCode.DATA, "log_truncated", f"line {number} is incomplete")
            try:
                event = upgrade("events", json.loads(raw), self.domain, f"line {number}")
                check_envelope(event)
            except (ValueError, TypeError) as exc:
                raise ForgeError(ExitCode.DATA, "event_invalid", f"line {number}: {exc}") from exc
            yield event

    def verify(self) -> VerifyResult:
        """Recompute the hash chain; report the first broken link."""
        expected = GENESIS_PREV
        count = 0
        for number, raw in self.lines():
            if not raw.endswith(b"\n"):
                return VerifyResult(count, False, number, "line is incomplete (interrupted write)")
            body = raw[:-1]
            try:
                event = json.loads(body)
                check_envelope(upgrade("events", event, self.domain, f"line {number}"))
            except (ValueError, TypeError, ForgeError) as exc:
                detail = exc.detail if isinstance(exc, ForgeError) else str(exc)
                return VerifyResult(count, False, number, f"malformed event: {detail}")
            if body != serialize(event):
                return VerifyResult(count, False, number, "line is not in canonical form")
            if event["prev"] != expected:
                return VerifyResult(
                    count, False, number, "prev does not match the previous line's hash"
                )
            expected = line_hash(body)
            count += 1
        return VerifyResult(count, True)


class Transaction:
    """Reads and appends made while a :meth:`EventStore.transaction` holds the lock."""

    def __init__(self, store: EventStore) -> None:
        self._store = store

    def events(self) -> Iterator[dict[str, Any]]:
        """Every event, as of now."""
        return self._store.events()

    def append(  # noqa: PLR0913 - mirrors EventStore.append
        self,
        event_type: str,
        *,
        actor: str,
        session: str,
        data: Mapping[str, Any] | None = None,
        item: str | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        """Append one event without taking the lock again."""
        return self._store._append_locked(
            event_type, actor=actor, session=session, data=data, item=item, title=title
        )


class _Lock:
    """An exclusive ``flock`` on the state folder's ``.lock``, with a timeout."""

    def __init__(self, path: Path, timeout: float) -> None:
        self.path = path
        self.timeout = timeout
        self.fd: int | None = None

    def __enter__(self) -> _Lock:
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(self.fd)
                    self.fd = None
                    raise ForgeError(
                        ExitCode.CONFLICT,
                        "lock_timeout",
                        f"could not lock {self.path} within {self.timeout:g}s",
                    ) from None
                time.sleep(0.01)

    def __exit__(self, *_: object) -> None:
        if self.fd is not None:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None
