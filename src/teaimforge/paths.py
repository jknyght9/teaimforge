# SPDX-License-Identifier: Apache-2.0
"""Where a domain's state lives under a project root."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from .domain import Domain
from .errors import ExitCode, ForgeError


@dataclass(frozen=True)
class Layout:
    """Paths of a project's state folder (``<root>/<state_dir>/``)."""

    root: Path
    state: Path

    @classmethod
    def at(cls, root: Path, domain: Domain) -> Layout:
        root = root.resolve()
        return cls(root=root, state=root / domain.state_dir)

    @property
    def config(self) -> Path:
        return self.state / "config.yaml"

    @property
    def events(self) -> Path:
        return self.state / "events.jsonl"

    @property
    def lock(self) -> Path:
        return self.state / ".lock"

    @property
    def index(self) -> Path:
        """The generated query cache; safe to delete."""
        return self.state / ".index.sqlite"


def find_root(domain: Domain, start: Path | None = None, explicit: Path | None = None) -> Layout:
    """The project whose state folder is ``explicit`` or the nearest one above ``start``."""
    if explicit is not None:
        layout = Layout.at(explicit, domain)
        if not layout.state.is_dir():
            raise ForgeError(
                ExitCode.NOT_FOUND,
                "not_initialized",
                f"no {domain.state_dir}/ in {layout.root}; run '{domain.name} init' there",
            )
        return layout
    here = (start or Path.cwd()).resolve()
    for candidate in (here, *here.parents):
        if (candidate / domain.state_dir).is_dir():
            return Layout.at(candidate, domain)
    raise ForgeError(
        ExitCode.NOT_FOUND,
        "not_initialized",
        f"no {domain.state_dir}/ found in {here} or any parent; run '{domain.name} init'",
    )


CHUNK = 1 << 20
#: How a rollup names a file kept beside it (archive.py writes, rollup_intact reads).
KEPT = re.compile(
    r"^Kept beside this file: `(archive/[A-Z]+-\d{4,}\.files/[^`]+)`, "
    r"(\d+) bytes, SHA-256 `([0-9a-f]{64})`\.$",
    re.MULTILINE,
)


def sha256_of(path: Path) -> str:
    """SHA-256 of a file, read in chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def rollup_intact(state: Path, rollup: str, sha256: str | None) -> bool:
    """Whether an archive rollup, and every file kept beside it, match the log.

    The log records the rollup's hash; the rollup records each kept file's size
    and hash, so one recorded hash covers them all.
    """
    path = state / rollup
    if sha256 is None or not path.is_file() or path.is_symlink() or sha256_of(path) != sha256:
        return False
    for match in KEPT.finditer(path.read_text(encoding="utf-8")):
        rel, size, digest = match.group(1), int(match.group(2)), match.group(3)
        kept = state / rel
        if ".." in rel.split("/") or kept.is_symlink() or not kept.is_file():
            return False
        if kept.stat().st_size != size or sha256_of(kept) != digest:
            return False
    return True
