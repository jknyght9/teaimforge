# SPDX-License-Identifier: Apache-2.0
"""Private state: its own git repository, encrypted backups, verified restores."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import tarfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from teaimforge import config as config_module
from teaimforge.archive import Archiver
from teaimforge.backup import MANIFEST, Backups, check_recipient
from teaimforge.config import init_project, parse_config
from teaimforge.domain import Domain
from teaimforge.errors import ExitCode, ForgeError
from teaimforge.events import EventStore
from teaimforge.identity import Identity
from teaimforge.items import Items, fold
from teaimforge.paths import Layout

OP = Identity("operator", "console")
ORCH = Identity("orchestrator", "s")
NOW = datetime(2026, 11, 23, 23, 30, tzinfo=UTC)

needs_age = pytest.mark.skipif(shutil.which("age") is None, reason="age is not installed")


def refused(call: Any) -> ForgeError:
    with pytest.raises(ForgeError) as err:
        call()
    return err.value


@pytest.fixture
def key(tmp_path: Path) -> tuple[Path, str]:
    """An age identity file and its public key."""
    if shutil.which("age-keygen") is None:
        pytest.skip("age-keygen is not installed")
    path = tmp_path / "keys" / "backup.key"
    path.parent.mkdir()
    subprocess.run(["age-keygen", "-o", str(path)], check=True, capture_output=True)
    public = next(
        line.split(": ", 1)[1]
        for line in path.read_text().splitlines()
        if line.startswith("# public key: ")
    )
    return path, public


@pytest.fixture
def out(tmp_path: Path) -> Path:
    folder = tmp_path / "backups"
    folder.mkdir()
    return folder


@pytest.fixture
def project(tmp_path: Path, domain: Domain) -> Layout:
    root = tmp_path / "project"
    root.mkdir()
    layout = init_project(root, domain, "demo")
    items = Items(layout, domain, ORCH)
    first = items.create("widget", "Login form", {})
    items.move(first.id, "BUILD")
    old = items.create("widget", "Old idea", {})
    items.move(old.id, "ABANDONED", note="dropped")
    Archiver(layout, domain, ORCH).archive(old.id)
    (layout.state / "active" / first.id / "notes.md").write_text("notes\n")
    return layout


def fresh(tmp_path: Path, domain: Domain, name: str = "restored") -> Layout:
    root = tmp_path / name
    root.mkdir()
    return Layout.at(root, domain)


# ------------------------------------------------------------ state repository


def test_init_makes_the_state_folder_its_own_repository(layout: Layout) -> None:
    assert (layout.state / ".git").is_dir()
    expected = ".lock\n.index.sqlite\n.run.json\n.identity/\n.*.tmp\n"
    assert (layout.state / ".gitignore").read_text() == expected
    top = subprocess.run(
        ["git", "-C", str(layout.state), "rev-parse", "--show-toplevel"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert Path(top).resolve() == layout.state.resolve()


def test_init_without_git(tmp_path: Path, domain: Domain, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda name: None)
    layout = init_project(tmp_path, domain, "demo")
    assert not (layout.state / ".git").exists()
    assert layout.events.exists()


def test_a_failing_git_is_not_fatal(
    tmp_path: Path, domain: Domain, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise subprocess.CalledProcessError(1, "git")

    monkeypatch.setattr("subprocess.run", boom)
    layout = init_project(tmp_path, domain, "demo")
    assert not config_module.init_state_repo(layout)


def test_backup_config_is_validated(domain: Domain, tmp_path: Path) -> None:
    text = 'schema: 1\nproject: "demo"\nbackup:\n  recipients: ["age1abc"]\n  dir: "~/b"\n'
    data = parse_config(text, domain, tmp_path / "c").data
    assert data["backup"] == {"recipients": ["age1abc"], "dir": "~/b"}


# --------------------------------------------------------------------- backup


@needs_age
def test_backup_then_restore_round_trips(
    project: Layout, domain: Domain, key: tuple[Path, str], out: Path, tmp_path: Path
) -> None:
    identity, public = key
    blob = bytes(range(256)) * 9000  # larger than one read
    (project.state / "active" / "WID-0001" / "shot.png").write_bytes(blob)
    before = fold(EventStore(project, domain).events(), domain)
    made = Backups(project, domain, OP).create(out, [public], "demo", now=NOW)
    assert made.path == out / "demo-20261123T233000Z.tar.gz.age"
    assert made.path.stat().st_mode & 0o777 == 0o600
    assert made.path.read_bytes().startswith(b"age-encryption.org/v1\n")
    assert b"Login form" not in made.path.read_bytes()
    assert (made.recipients, made.chain_ok) == (1, True)
    assert made.as_dict()["path"] == str(made.path)
    assert not list(out.glob(".*.tmp"))
    last = list(EventStore(project, domain).events())[-1]
    assert last["type"] == "backed_up"
    assert last["data"]["file"] == made.path.name
    assert last["data"]["events"] == made.events

    target = fresh(tmp_path, domain)
    done = Backups(target, domain, OP).restore(made.path, identity)
    assert done.state == target.state
    assert (done.events, done.files) == (made.events, made.files)
    assert done.created == "2026-11-23T23:30:00Z"
    assert done.as_dict()["state"] == str(target.state)
    store = EventStore(target, domain)
    assert store.verify().ok
    events = list(store.events())
    assert events[-1]["type"] == "restored"
    assert events[-1]["data"]["archive"] == made.path.name
    assert fold(events, domain) == before
    assert (target.state / "active" / "WID-0001" / "notes.md").read_text() == "notes\n"
    assert (target.state / "active" / "WID-0001" / "shot.png").read_bytes() == blob
    assert (target.state / "archive" / "WID-0002.md").is_file()
    assert (target.state / ".git" / "HEAD").is_file()
    assert "/.testforge/" in (target.root / ".gitignore").read_text()
    assert not list(target.root.glob(".testforge.restore-*"))


@needs_age
def test_the_lock_cache_and_temporary_files_are_left_out(project: Layout, domain: Domain) -> None:
    (project.state / ".index.sqlite").write_bytes(b"cache")
    (project.state / "active" / ".spec.md.abc.tmp").write_text("half")
    names = {rel for rel, _ in Backups(project, domain, OP).files()}
    assert ".lock" not in names
    assert ".index.sqlite" not in names
    assert "active/.spec.md.abc.tmp" not in names
    assert {"events.jsonl", "config.yaml", ".gitignore", "archive/WID-0002.md"} <= names


def test_links_are_refused(project: Layout, domain: Domain, tmp_path: Path) -> None:
    (project.state / "leak").symlink_to(tmp_path)
    err = refused(lambda: list(Backups(project, domain, OP).files()))
    assert (err.code, err.reason) == (ExitCode.DATA, "backup_link")


@pytest.mark.parametrize(
    ("who", "recipients", "where", "reason"),
    [
        (ORCH, ["age1x"], "out", "role_not_allowed"),
        (None, ["age1x"], "out", "role_not_allowed"),
        (OP, [], "out", "no_recipient"),
        (OP, ["hunter2"], "out", "recipient_invalid"),
        (OP, ["age1x"], "inside", "backup_inside_project"),
        (OP, ["age1x"], "missing", "backup_dir_missing"),
    ],
)
def test_backup_refusals(
    project: Layout,
    domain: Domain,
    out: Path,
    who: Identity | None,
    recipients: list[str],
    where: str,
    reason: str,
) -> None:
    folder = {"out": out, "inside": project.root / "b", "missing": out / "nope"}[where]
    (project.root / "b").mkdir()
    err = refused(lambda: Backups(project, domain, who).create(folder, recipients, "demo"))
    assert err.reason == reason


def test_recipients_look_like_keys() -> None:
    assert check_recipient("ssh-ed25519 AAAA me") == "ssh-ed25519 AAAA me"
    assert refused(lambda: check_recipient("age1x\nage1y")).reason == "recipient_invalid"


def test_without_age(
    project: Layout, domain: Domain, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("shutil.which", lambda name: None)
    err = refused(lambda: Backups(project, domain, OP).create(out, ["age1x"], "demo"))
    assert (err.code, err.reason) == (ExitCode.NOT_FOUND, "age_missing")
    assert "https://age-encryption.org" in err.detail


@needs_age
def test_age_rejecting_a_key_leaves_nothing_behind(
    project: Layout, domain: Domain, out: Path
) -> None:
    count = len(list(EventStore(project, domain).lines()))
    err = refused(lambda: Backups(project, domain, OP).create(out, ["age1nope"], "demo"))
    assert (err.code, err.reason) == (ExitCode.USAGE, "age_failed")
    assert list(out.iterdir()) == []
    assert len(list(EventStore(project, domain).lines())) == count


@needs_age
def test_a_second_backup_in_the_same_second_conflicts(
    project: Layout, domain: Domain, key: tuple[Path, str], out: Path
) -> None:
    backups = Backups(project, domain, OP)
    backups.create(out, [key[1]], "demo", now=NOW)
    err = refused(lambda: backups.create(out, [key[1]], "demo", now=NOW))
    assert (err.code, err.reason) == (ExitCode.CONFLICT, "backup_exists")


@needs_age
def test_a_broken_chain_is_still_backed_up_and_reported(
    project: Layout, domain: Domain, key: tuple[Path, str], out: Path
) -> None:
    lines = project.events.read_bytes().splitlines()
    lines[1] = lines[1].replace(b'"BUILD"', b'"REVIEW"')
    project.events.write_bytes(b"".join(line + b"\n" for line in lines))
    made = Backups(project, domain, OP).create(out, [key[1]], "demo", now=NOW)
    assert not made.chain_ok


# -------------------------------------------------------------------- restore


def encrypt(tmp_path: Path, public: str, members: dict[str, bytes], name: str = "x") -> Path:
    """An archive with exactly ``members``, for restores that must fail."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for member, data in members.items():
            info = tarfile.TarInfo(member)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    path = tmp_path / f"{name}.tar.gz.age"
    subprocess.run(
        ["age", "--encrypt", "--recipient", public, "-o", str(path)],
        input=buffer.getvalue(),
        check=True,
    )
    return path


def manifest(contents: dict[str, bytes], **extra: Any) -> bytes:
    doc = {
        "team": "testforge",
        "created": "2026-11-23T23:30:00Z",
        "events": 0,
        "tip": "sha256:" + hashlib.sha256(b"").hexdigest(),
        "files": {k: hashlib.sha256(v).hexdigest() for k, v in contents.items()},
        **extra,
    }
    return json.dumps(doc).encode()


@needs_age
def test_restore_refuses_to_overwrite(
    project: Layout, domain: Domain, key: tuple[Path, str], out: Path
) -> None:
    made = Backups(project, domain, OP).create(out, [key[1]], "demo", now=NOW)
    err = refused(lambda: Backups(project, domain, OP).restore(made.path, key[0]))
    assert (err.code, err.reason) == (ExitCode.REFUSED, "already_initialized")


def test_restore_needs_the_operator_and_real_files(tmp_path: Path, domain: Domain) -> None:
    target = fresh(tmp_path, domain)
    assert refused(lambda: Backups(target, domain, ORCH).restore(tmp_path, tmp_path)).reason == (
        "role_not_allowed"
    )
    err = refused(lambda: Backups(target, domain, OP).restore(tmp_path / "a", tmp_path / "k"))
    assert (err.code, err.reason) == (ExitCode.NOT_FOUND, "archive_missing")


@needs_age
def test_the_wrong_key_cannot_restore(
    project: Layout, domain: Domain, key: tuple[Path, str], out: Path, tmp_path: Path
) -> None:
    made = Backups(project, domain, OP).create(out, [key[1]], "demo", now=NOW)
    other = tmp_path / "other.key"
    subprocess.run(["age-keygen", "-o", str(other)], check=True, capture_output=True)
    target = fresh(tmp_path, domain)
    err = refused(lambda: Backups(target, domain, OP).restore(made.path, other))
    assert (err.code, err.reason) == (ExitCode.DATA, "backup_unreadable")
    assert not target.state.exists()
    assert not list(target.root.glob(".testforge.restore-*"))


@needs_age
@pytest.mark.parametrize(
    ("members", "detail"),
    [
        ({"state/events.jsonl": b""}, "has no BACKUP.json"),
        (
            {"state/events.jsonl": b"", MANIFEST: manifest({"events.jsonl": b""}, team="other")},
            "the backup is of a 'other' project",
        ),
        ({"state/events.jsonl": b"", MANIFEST: manifest({"events.jsonl": b"x"})}, "recorded hash"),
        (
            {"state/events.jsonl": b"", MANIFEST: manifest({"events.jsonl": b"", "a.md": b""})},
            "files do not match BACKUP.json: a.md",
        ),
        (
            {"state/events.jsonl": b"", MANIFEST: manifest({"events.jsonl": b""}, files=[])},
            "no file list",
        ),
        (
            {"state/events.jsonl": b"", MANIFEST: manifest({"events.jsonl": b""}, events=4)},
            "does not end where the backup recorded",
        ),
        (
            {"state/events.jsonl": b"{}\n", MANIFEST: manifest({"events.jsonl": b"{}\n"})},
            "event log line 1",
        ),
    ],
)
def test_a_doctored_backup_is_refused(
    domain: Domain, key: tuple[Path, str], tmp_path: Path, members: dict[str, bytes], detail: str
) -> None:
    archive = encrypt(tmp_path, key[1], members)
    target = fresh(tmp_path, domain)
    err = refused(lambda: Backups(target, domain, OP).restore(archive, key[0]))
    assert (err.code, err.reason) == (ExitCode.DATA, "backup_invalid")
    assert detail in err.detail
    assert not target.state.exists()


@needs_age
@pytest.mark.parametrize("name", ["state/../../escape", "/etc/x", "other/file", "state"])
def test_entries_outside_the_state_folder_are_refused(
    domain: Domain, key: tuple[Path, str], tmp_path: Path, name: str
) -> None:
    archive = encrypt(tmp_path, key[1], {name: b"x"})
    target = fresh(tmp_path, domain)
    err = refused(lambda: Backups(target, domain, OP).restore(archive, key[0]))
    assert err.reason == "backup_unreadable"
    assert "unexpected entry" in err.detail
    assert not (tmp_path / "escape").exists()


def test_backups_made_before_0_22_name_their_team_forge(layout: Layout, domain: Domain) -> None:
    backups = Backups(layout, domain, OP)
    old = {"forge": "testforge", "files": {}}
    with pytest.raises(ForgeError) as caught:
        backups._check({"forge": "elsewhere", "files": {}}, layout)
    assert "'elsewhere' project" in caught.value.detail
    with pytest.raises(ForgeError) as caught:
        backups._check(old, layout)
    assert "'elsewhere'" not in caught.value.detail  # the team matched; later checks speak
