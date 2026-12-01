# SPDX-License-Identifier: Apache-2.0
"""FEAT-0002: the locked, fsynced, hash-chained event log."""

from __future__ import annotations

import fcntl
import itertools
import json
import os
import subprocess
import sys
import textwrap
from datetime import UTC, datetime
from pathlib import Path

import pytest

from teaimforge import events as events_mod
from teaimforge.domain import Domain
from teaimforge.errors import ExitCode, ForgeError
from teaimforge.events import (
    GENESIS_PREV,
    MAX_LINE_BYTES,
    EventStore,
    check_envelope,
    line_hash,
    serialize,
    utc_timestamp,
)
from teaimforge.paths import Layout


def raw_lines(store: EventStore) -> list[bytes]:
    return store.layout.events.read_bytes().splitlines()


def test_first_event_chains_from_genesis(store: EventStore) -> None:
    event = store.append(
        "created",
        actor="orchestrator",
        session="s1",
        data={"kind": "feature"},
        item="FEAT-0001",
        title="A",
    )
    assert event["prev"] == GENESIS_PREV
    assert event["v"] == 2
    assert event["id"].startswith("evt_")


def test_each_event_chains_to_the_previous_line(store: EventStore) -> None:
    for i in range(5):
        store.append(
            "state",
            actor="orchestrator",
            session="s1",
            data={"to": f"S{i}"},
            item="FEAT-0001",
            title="A",
        )
    lines = raw_lines(store)
    for previous, current in itertools.pairwise(lines):
        assert json.loads(current)["prev"] == line_hash(previous)
    assert store.verify().ok
    assert store.verify().events == 5


def test_lines_are_canonical_and_newline_terminated(store: EventStore) -> None:
    event = store.append("insight", actor="verifier", session="s1", data={"summary": "naïve ✓"})
    data = store.layout.events.read_bytes()
    assert data.endswith(b"\n")
    assert data.rstrip(b"\n") == serialize(event)
    assert "naïve ✓".encode() in data


def test_verify_empty_and_missing_logs(store: EventStore, layout: Layout) -> None:
    assert store.verify().ok
    assert store.verify().events == 0
    layout.events.unlink()
    assert store.verify().ok
    assert list(store.events()) == []


def test_tampering_is_detected_at_the_next_line(store: EventStore) -> None:
    for i in range(4):
        store.append("insight", actor="verifier", session="s1", data={"n": i})
    lines = raw_lines(store)
    lines[1] = lines[1].replace(b'"n":1', b'"n":7')
    store.layout.events.write_bytes(b"\n".join(lines) + b"\n")
    result = store.verify()
    assert not result.ok
    assert result.line == 3
    assert "prev" in (result.reason or "")


def test_deleting_a_line_is_detected(store: EventStore) -> None:
    for i in range(3):
        store.append("insight", actor="verifier", session="s1", data={"n": i})
    lines = raw_lines(store)
    del lines[1]
    store.layout.events.write_bytes(b"\n".join(lines) + b"\n")
    assert store.verify().line == 2


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (lambda b: b + b"{not json\n", "malformed"),
        (lambda b: b + b'{"x": 1}\n', "malformed"),
        (lambda b: b + b'{"v":1}', "incomplete"),
    ],
)
def test_verify_reports_bad_lines(store: EventStore, mutate: object, reason: str) -> None:
    store.append("insight", actor="verifier", session="s1", data={})
    data = store.layout.events.read_bytes()
    store.layout.events.write_bytes(mutate(data))  # type: ignore[operator]
    result = store.verify()
    assert not result.ok
    assert result.line == 2
    assert reason in (result.reason or "")


def test_non_canonical_line_is_detected(store: EventStore) -> None:
    store.append("insight", actor="verifier", session="s1", data={"a": 1})
    event = json.loads(store.layout.events.read_bytes())
    store.layout.events.write_bytes(json.dumps(event, indent=None).encode() + b"\n")
    assert "canonical" in (store.verify().reason or "")


def test_append_after_truncated_write_is_refused(store: EventStore) -> None:
    store.append("insight", actor="verifier", session="s1", data={})
    with store.layout.events.open("ab") as handle:
        handle.write(b'{"v":1')
    with pytest.raises(ForgeError) as exc:
        store.append("insight", actor="verifier", session="s1", data={})
    assert exc.value.reason == "log_truncated"


def test_events_reader(store: EventStore) -> None:
    store.append(
        "created", actor="orchestrator", session="s1", data={}, item="FEAT-0001", title="A"
    )
    store.append("widget_made", actor="developer", session="s1", data={"size": 2})
    kinds = [e["type"] for e in store.events()]
    assert kinds == ["created", "widget_made"]


def test_reader_rejects_malformed_and_incomplete_lines(store: EventStore) -> None:
    store.append("insight", actor="verifier", session="s1", data={})
    path = store.layout.events
    path.write_bytes(path.read_bytes() + b"oops\n")
    with pytest.raises(ForgeError) as exc:
        list(store.events())
    assert exc.value.reason == "event_invalid"
    path.write_bytes(path.read_bytes() + b'{"v":1')
    with pytest.raises(ForgeError):
        list(EventStore(store.layout, store.domain).events())


def test_reader_accepts_unknown_types(store: EventStore, domain: Domain) -> None:
    other = Domain("otherforge", "Other", ".testforge", "OTHER", event_types=("future_thing",))
    EventStore(store.layout, other).append(
        "future_thing", actor="orchestrator", session="s1", data={}
    )
    assert [e["type"] for e in store.events()] == ["future_thing"]
    assert store.verify().ok


def test_writer_rejects_unknown_types(store: EventStore) -> None:
    with pytest.raises(ForgeError) as exc:
        store.append("made_up", actor="verifier", session="s1", data={})
    assert exc.value.code == ExitCode.DATA
    assert store.layout.events.read_bytes() == b""


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"actor": "Verifier"}, "actor"),
        ({"actor": ""}, "actor"),
        ({"session": ""}, "session"),
        ({"item": "feat-1", "title": "x"}, "item"),
        ({"item": "FEAT-0001", "title": None}, "title"),
        ({"item": "FEAT-0001", "title": ""}, "title"),
        ({"item": "FEAT-0001", "title": "x" * 81}, "title"),
        ({"item": "FEAT-0001", "title": "two\nlines"}, "title"),
        ({"title": "orphan title"}, "title"),
    ],
)
def test_invalid_events_are_refused(
    store: EventStore, kwargs: dict[str, object], message: str
) -> None:
    args: dict[str, object] = {"actor": "verifier", "session": "s1", "item": None, "title": None}
    args.update(kwargs)
    with pytest.raises(ForgeError) as exc:
        store.append("insight", data={}, **args)  # type: ignore[arg-type]
    assert message in exc.value.detail
    assert store.layout.events.read_bytes() == b""


def test_oversized_event_is_refused(store: EventStore) -> None:
    with pytest.raises(ForgeError) as exc:
        store.append("insight", actor="verifier", session="s1", data={"blob": "x" * MAX_LINE_BYTES})
    assert exc.value.code == ExitCode.USAGE
    assert exc.value.reason == "event_too_large"
    assert store.layout.events.read_bytes() == b""


def test_lock_timeout_exits_4(store: EventStore, layout: Layout) -> None:
    fd = os.open(layout.lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        quick = EventStore(layout, store.domain, lock_timeout=0.05)
        with pytest.raises(ForgeError) as exc:
            quick.append("insight", actor="verifier", session="s1", data={})
        assert exc.value.code == ExitCode.CONFLICT
        assert int(exc.value.code) == 4
        assert exc.value.reason == "lock_timeout"
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    store.append("insight", actor="verifier", session="s1", data={})  # lock released: works again


def test_fifty_concurrent_writers(store: EventStore, layout: Layout) -> None:
    package = events_mod.__name__.rsplit(".", 1)[0]
    script = textwrap.dedent(
        f"""
        import sys
        from {package}.domain import Domain
        from {package}.events import EventStore
        from {package}.paths import Layout
        from pathlib import Path
        domain = Domain("testforge", "Testforge", ".testforge", "TESTFORGE")
        store = EventStore(Layout.at(Path(sys.argv[1]), domain), domain, lock_timeout=60)
        for i in range(4):
            store.append("insight", actor="operator", session="w" + sys.argv[2], data={{"i": i}})
        """
    )
    procs = [
        subprocess.Popen([sys.executable, "-c", script, str(layout.root), str(n)])
        for n in range(50)
    ]
    assert all(p.wait(timeout=120) == 0 for p in procs)
    result = store.verify()
    assert result.ok, result
    assert result.events == 200
    sessions = {e["session"] for e in store.events()}
    assert len(sessions) == 50


def test_envelope_check_directly() -> None:
    good = {
        "v": 2,
        "id": "evt_01JD3Q9X7Z8M4N2P5R6S7T8V9W",
        "ts": "2026-11-18T16:04:11.523Z",
        "type": "insight",
        "actor": "verifier",
        "session": "s",
        "data": {},
        "prev": GENESIS_PREV,
    }
    check_envelope(good)
    for key, value in [
        ("v", 3),
        ("v", 1),
        ("v", True),
        ("id", "evt_bad"),
        ("ts", "2026-11-18 16:04:11"),
        ("type", ""),
        ("data", []),
        ("prev", "md5:abc"),
    ]:
        with pytest.raises(ValueError):
            check_envelope({**good, key: value})
    with pytest.raises(ValueError, match="missing"):
        check_envelope({k: v for k, v in good.items() if k != "prev"})
    with pytest.raises(ValueError, match="unknown field"):
        check_envelope({**good, "extra": 1})


def test_utc_timestamp_format() -> None:
    moment = datetime(2026, 11, 18, 16, 4, 11, 523999, tzinfo=UTC)
    assert utc_timestamp(moment) == "2026-11-18T16:04:11.523Z"
    assert utc_timestamp().endswith("Z")


def test_fsync_is_called(store: EventStore, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    real = os.fsync

    def tracking_fsync(fd: int) -> None:
        calls.append(fd)
        real(fd)

    monkeypatch.setattr(os, "fsync", tracking_fsync)
    store.append("insight", actor="verifier", session="s1", data={})
    assert calls


def test_large_log_tail_read(store: EventStore) -> None:
    for i in range(60):
        store.append("insight", actor="verifier", session="s1", data={"pad": "y" * 200, "i": i})
    assert store.verify().ok
    assert store.verify().events == 60


def test_store_on_path_without_log(tmp_path: Path, domain: Domain) -> None:
    layout = Layout.at(tmp_path, domain)
    layout.state.mkdir()
    EventStore(layout, domain).append("insight", actor="verifier", session="s1", data={})
    assert EventStore(layout, domain).verify().events == 1
