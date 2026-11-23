# SPDX-License-Identifier: Apache-2.0
"""Upgrade an older record to the current schema while reading it.

The compatibility rule is that a reader of version N accepts every record of
version N or lower. Readers call :func:`upgrade` before validating, so the
rest of the core only ever sees current records; ``<forge> migrate`` then
rewrites the files so the upgrade is paid once.
"""

from __future__ import annotations

from typing import Any

from .domain import Domain
from .errors import ExitCode, ForgeError
from .versions import VERSIONED

_KEPT = ("id", "ts", "prev")  # an event's identity and chain link never change


def version_of(kind: str, record: Any) -> int | None:
    """The record's version, or None if it has none worth upgrading from."""
    key, _ = VERSIONED[kind]
    if not isinstance(record, dict):
        return None
    value = record.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def upgrade(kind: str, record: Any, domain: Domain, where: str) -> Any:
    """``record`` at the current version; anything else is returned for validation to report.

    DATA (``migration_missing``) when an older record has no migration path.
    """
    version = version_of(kind, record)
    key, current = VERSIONED[kind]
    if version is None or version >= current:
        return record
    out: dict[str, Any] = dict(record)
    while version < current:
        step = domain.migration(kind, version)
        if step is None:
            raise ForgeError(
                ExitCode.DATA,
                "migration_missing",
                f"{where}: {kind.replace('_', '-')} schema {version} is older than "
                f"{domain.name} can read (no migration to {version + 1})",
            )
        upgraded = step.apply(dict(out))
        if kind == "events":
            upgraded.update({k: out[k] for k in _KEPT if k in out})
        version += 1
        upgraded[key] = version
        out = upgraded
    return out
