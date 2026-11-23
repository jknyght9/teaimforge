# SPDX-License-Identifier: Apache-2.0
"""Where a domain's state lives under a project root."""

from __future__ import annotations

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
