# SPDX-License-Identifier: Apache-2.0
"""Encrypted backups of the state folder, and verified restores.

A backup is a gzipped tar of the state folder (its git history included; the
lock and caches left out) streamed straight into ``age``, so no unencrypted copy
ever touches the disk. The archive ends with ``BACKUP.json``: the forge, the
time, the log's event count and last hash, and the SHA-256 of every file.

A restore decrypts into a private folder beside the target, checks every file
against the manifest and the log's hash chain against the recorded last hash,
and only then moves the folder into place. It never restores over an existing
state folder.

Both are operator-only: a backup holds every message and decision, and
``--recipient`` chooses who can read it.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess  # nosec B404
import tarfile
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import IO, Any

from .config import ensure_gitignored
from .domain import OPERATOR, Domain
from .errors import ExitCode, ForgeError
from .events import EventStore
from .identity import Identity
from .paths import CHUNK, Layout, sha256_of

MANIFEST = "BACKUP.json"
PREFIX = "state"
SUFFIX = ".tar.gz.age"
#: Not backed up: the lock, the index cache, and interrupted atomic writes.
SKIPPED = (".lock", ".index.sqlite", ".run.json")
KEYS = ".identity/"  # session keys: never leave the machine
_RECIPIENT_PREFIXES = ("age1", "ssh-ed25519 ", "ssh-rsa ")


@dataclass(frozen=True)
class BackupResult:
    path: Path
    events: int
    files: int
    recipients: int
    chain_ok: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "events": self.events,
            "files": self.files,
            "recipients": self.recipients,
            "chain_ok": self.chain_ok,
        }


@dataclass(frozen=True)
class RestoreResult:
    state: Path
    archive: Path
    created: str
    events: int
    files: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "state": str(self.state),
            "archive": str(self.archive),
            "created": self.created,
            "events": self.events,
            "files": self.files,
        }


def find_age() -> str:
    """The ``age`` executable; NOT_FOUND with how to get it."""
    age = shutil.which("age")
    if age is None:
        raise ForgeError(
            ExitCode.NOT_FOUND,
            "age_missing",
            "backups are encrypted with age; install it (https://age-encryption.org) and retry",
        )
    return age


def check_recipient(recipient: str) -> str:
    """USAGE unless ``recipient`` looks like an age or SSH public key."""
    if not recipient.startswith(_RECIPIENT_PREFIXES) or "\n" in recipient:
        raise ForgeError(
            ExitCode.USAGE,
            "recipient_invalid",
            f"{recipient[:24]!r} is not an age public key (age1…) or an SSH public key",
        )
    return recipient


def _inside(path: Path, folder: Path) -> bool:
    try:
        path.resolve().relative_to(folder.resolve())
    except ValueError:
        return False
    return True


def _require_operator(identity: Identity | None, what: str) -> Identity:
    if identity is None or identity.role != OPERATOR:
        raise ForgeError(ExitCode.REFUSED, "role_not_allowed", f"only the operator {what}")
    return identity


class Backups:
    def __init__(self, layout: Layout, domain: Domain, identity: Identity | None) -> None:
        self.layout = layout
        self.domain = domain
        self.identity = identity
        self.store = EventStore(layout, domain)

    # ------------------------------------------------------------- backup

    def files(self) -> Iterator[tuple[str, Path]]:
        """``(path relative to the state folder, path)`` for each file backed up."""
        for top, dirs, names in os.walk(self.layout.state, followlinks=False):
            dirs.sort()
            for name in [*dirs, *names]:
                path = Path(top, name)
                if path.is_symlink():
                    rel = path.relative_to(self.layout.state).as_posix()
                    raise ForgeError(
                        ExitCode.DATA,
                        "backup_link",
                        f"{self.domain.state_dir}/{rel} is a link; links are not backed up",
                    )
            for name in sorted(names):
                path = Path(top, name)
                rel = path.relative_to(self.layout.state).as_posix()
                if (
                    rel in SKIPPED
                    or rel.startswith(KEYS)
                    or (name.startswith(".") and name.endswith(".tmp"))
                ):
                    continue
                yield rel, path

    def create(
        self,
        to: Path,
        recipients: Sequence[str],
        project: str,
        now: datetime | None = None,
    ) -> BackupResult:
        """Write ``<to>/<project>-<UTC time>.tar.gz.age``; operator only."""
        who = _require_operator(self.identity, "makes backups")
        if not recipients:
            raise ForgeError(
                ExitCode.USAGE,
                "no_recipient",
                "name who can decrypt the backup: --recipient, or backup.recipients "
                "in config.yaml (an age public key from age-keygen)",
            )
        keys = [check_recipient(r) for r in recipients]
        to = to.expanduser()
        if _inside(to, self.layout.root):
            raise ForgeError(
                ExitCode.USAGE,
                "backup_inside_project",
                f"{to} is inside the project; choose a folder outside {self.layout.root}",
            )
        if not to.is_dir():
            raise ForgeError(ExitCode.NOT_FOUND, "backup_dir_missing", f"{to} does not exist")
        age = find_age()
        moment = (now or datetime.now(UTC)).astimezone(UTC)
        target = to / f"{project}-{moment.strftime('%Y%m%dT%H%M%SZ')}{SUFFIX}"
        if target.exists():
            raise ForgeError(ExitCode.CONFLICT, "backup_exists", f"{target} already exists")
        with self.store.transaction() as tx:
            check = self.store.verify()
            size, tip = self.store.tip()
            fd, tmp = tempfile.mkstemp(dir=to, prefix=f".{target.name}.", suffix=".tmp")
            try:
                count = self._encrypt(age, keys, fd, moment=moment, events=check.events, tip=tip)
                os.replace(tmp, target)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
            tx.append(
                "backed_up",
                actor=who.role,
                session=who.session,
                data={
                    "file": target.name,
                    "dir": str(to),
                    "events": check.events,
                    "tip": tip,
                    "bytes": size,
                    "recipients": len(keys),
                    "chain_ok": check.ok,
                },
            )
        return BackupResult(target, check.events, count, len(keys), check.ok)

    def _encrypt(  # noqa: PLR0913 - the pieces of one archive
        self,
        age: str,
        keys: Sequence[str],
        fd: int,
        *,
        moment: datetime,
        events: int,
        tip: str,
    ) -> int:
        args = [age, "--encrypt"]
        for key in keys:
            args += ["--recipient", key]
        with os.fdopen(fd, "wb") as out:
            proc = subprocess.Popen(  # noqa: S603 - fixed arguments, age from PATH
                args, stdin=subprocess.PIPE, stdout=out, stderr=subprocess.PIPE
            )  # nosec B603
            if proc.stdin is None:  # pragma: no cover - stdin=PIPE above
                raise ForgeError(ExitCode.INTERNAL, "age_failed", "no pipe to age")
            hashes: dict[str, str] = {}
            try:
                self._write_tar(proc.stdin, hashes, moment=moment, events=events, tip=tip)
            except BrokenPipeError:
                pass  # age exited early; its status and message say why
            finally:
                with contextlib.suppress(BrokenPipeError):
                    proc.stdin.close()
                stderr = proc.stderr.read() if proc.stderr else b""
                code = proc.wait()
            out.flush()
            os.fsync(out.fileno())
        if code != 0:
            raise ForgeError(ExitCode.USAGE, "age_failed", _first_line(stderr))
        return len(hashes)

    def _write_tar(
        self,
        sink: IO[bytes],
        hashes: dict[str, str],
        moment: datetime,
        events: int,
        tip: str,
    ) -> None:
        with tarfile.open(fileobj=sink, mode="w|gz") as tar:
            for rel, path in self.files():
                hashes[rel] = _add_file(tar, f"{PREFIX}/{rel}", path)
            manifest = {
                "team": self.domain.name,
                "created": moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "events": events,
                "tip": tip,
                "files": hashes,
            }
            _add(tar, MANIFEST, json.dumps(manifest, indent=1, sort_keys=True).encode())

    # ------------------------------------------------------------ restore

    def restore(self, archive: Path, identity_file: Path) -> RestoreResult:
        """Decrypt ``archive`` into this layout's state folder, which must not exist."""
        who = _require_operator(self.identity, "restores backups")
        state = self.layout.state
        if state.exists():
            raise ForgeError(
                ExitCode.REFUSED,
                "already_initialized",
                f"{state} exists; move it aside before restoring over it",
            )
        archive, identity_file = archive.expanduser(), identity_file.expanduser()
        for path, what in ((archive, "archive"), (identity_file, "identity")):
            if not path.is_file():
                raise ForgeError(ExitCode.NOT_FOUND, f"{what}_missing", f"{path} does not exist")
        age = find_age()
        work = Path(tempfile.mkdtemp(dir=self.layout.root, prefix=f".{state.name}.restore-"))
        try:
            manifest = self._decrypt(age, archive, identity_file, work)
            staged = Layout(root=self.layout.root, state=work / PREFIX)
            self._check(manifest, staged)
            os.rename(staged.state, state)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        ensure_gitignored(self.layout.root, self.domain)
        self.store.append(
            "restored",
            actor=who.role,
            session=who.session,
            data={
                "archive": archive.name,
                "created": manifest["created"],
                "events": manifest["events"],
                "tip": manifest["tip"],
            },
        )
        return RestoreResult(
            state,
            archive,
            str(manifest["created"]),
            int(manifest["events"]),
            len(manifest["files"]),
        )

    def _decrypt(self, age: str, archive: Path, identity: Path, work: Path) -> dict[str, Any]:
        args = [age, "--decrypt", "--identity", str(identity), str(archive)]
        proc = subprocess.Popen(  # noqa: S603 - fixed arguments, age from PATH
            args, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )  # nosec B603
        if proc.stdout is None:  # pragma: no cover - stdout=PIPE above
            raise ForgeError(ExitCode.INTERNAL, "age_failed", "no pipe from age")
        manifest: dict[str, Any] | None = None
        try:
            with tarfile.open(fileobj=proc.stdout, mode="r|gz") as tar:
                for member in tar:
                    if member.name == MANIFEST and member.isfile():
                        manifest = json.loads(_read(tar, member))
                        continue
                    _extract(tar, member, work)
        except (tarfile.TarError, EOFError, OSError, ValueError) as exc:
            proc.kill()
            stderr = proc.stderr.read() if proc.stderr else b""
            proc.wait()
            detail = _first_line(stderr) if stderr.strip() else str(exc)
            raise ForgeError(ExitCode.DATA, "backup_unreadable", f"{archive}: {detail}") from exc
        finally:
            proc.stdout.close()
        stderr = proc.stderr.read() if proc.stderr else b""
        if proc.wait() != 0:
            raise ForgeError(
                ExitCode.DATA, "backup_unreadable", f"{archive}: {_first_line(stderr)}"
            )
        if manifest is None:
            raise ForgeError(ExitCode.DATA, "backup_invalid", f"{archive} has no {MANIFEST}")
        return manifest

    def _check(self, manifest: Mapping[str, Any], staged: Layout) -> None:
        def bad(detail: str) -> ForgeError:
            return ForgeError(ExitCode.DATA, "backup_invalid", detail)

        team = manifest.get("team", manifest.get("forge"))  # "forge" before 0.22
        if team != self.domain.name:
            raise bad(f"the backup is of a {team!r} project, not {self.domain.name}")
        files = manifest.get("files")
        if not isinstance(files, dict):
            raise bad(f"{MANIFEST} has no file list")
        found = (
            {
                p.relative_to(staged.state).as_posix(): p
                for p in staged.state.rglob("*")
                if p.is_file()
            }
            if staged.state.is_dir()
            else {}
        )
        if set(found) != set(files):
            extra = sorted(set(found) ^ set(files))
            raise bad(f"files do not match {MANIFEST}: {', '.join(extra[:5])}")
        for rel, path in found.items():
            if sha256_of(path) != files[rel]:
                raise bad(f"{rel} does not match its recorded hash")
        result = EventStore(staged, self.domain).verify()
        if not result.ok:
            raise bad(f"event log line {result.line}: {result.reason}")
        if (result.events, EventStore(staged, self.domain).tip()[1]) != (
            manifest.get("events"),
            manifest.get("tip"),
        ):
            raise bad("the event log does not end where the backup recorded")


def _add(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = 0o600
    tar.addfile(info, io.BytesIO(data))


class _Hashing(io.RawIOBase):
    """A file read through once, hashing as it goes."""

    def __init__(self, handle: IO[bytes]) -> None:
        self.handle = handle
        self.digest = hashlib.sha256()

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        data = self.handle.read(size)
        self.digest.update(data)
        return data


def _add_file(tar: tarfile.TarFile, name: str, path: Path) -> str:
    """Stream one file into the archive in chunks; return its SHA-256."""
    with path.open("rb") as handle:
        info = tarfile.TarInfo(name)
        info.size = os.fstat(handle.fileno()).st_size
        info.mode = 0o600
        reader = _Hashing(handle)
        tar.addfile(info, reader)
        return reader.digest.hexdigest()


def _read(tar: tarfile.TarFile, member: tarfile.TarInfo) -> bytes:
    handle: IO[bytes] | None = tar.extractfile(member)
    if handle is None:  # pragma: no cover - isfile() was checked
        raise ValueError(f"{member.name} has no data")
    return handle.read()


def _extract(tar: tarfile.TarFile, member: tarfile.TarInfo, work: Path) -> None:
    """Write one regular file under ``work/state``; anything else is refused."""
    name = PurePosixPath(member.name)
    if (
        not member.isfile()
        or name.is_absolute()
        or ".." in name.parts
        or name.parts[:1] != (PREFIX,)
        or len(name.parts) < 2
    ):
        raise ValueError(f"unexpected entry {member.name!r}")
    target = work.joinpath(*name.parts)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle: IO[bytes] | None = tar.extractfile(member)
    if handle is None:  # pragma: no cover - isfile() was checked
        raise ValueError(f"{member.name} has no data")
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        shutil.copyfileobj(handle, out, CHUNK)


def _first_line(stderr: bytes) -> str:
    text = stderr.decode("utf-8", "replace").strip()
    return text.splitlines()[0] if text else "age failed"
