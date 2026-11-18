# SPDX-License-Identifier: Apache-2.0
"""What a domain plugin tells the core about itself (CORE.md §3)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from .schema import Field

_NAME = re.compile(r"^[a-z][a-z0-9]*$")
_PREFIX = re.compile(r"^[A-Z][A-Z0-9]*$")
_EVENT_TYPE = re.compile(r"^[a-z][a-z0-9_]*$")
_ROLE = re.compile(r"^[a-z][a-z-]*$")

#: Roles every domain has. The orchestrator is the main Claude Code session; the
#: operator is the human, and is never taken from an agent definition.
ORCHESTRATOR = "orchestrator"
OPERATOR = "operator"
CORE_ROLES: tuple[str, ...] = (ORCHESTRATOR, OPERATOR)


@dataclass(frozen=True)
class Domain:
    """A domain plugin's identity and its additions to the core.

    Everything a domain adds is additive: it cannot remove or loosen core rules.
    """

    name: str
    title: str
    state_dir: str
    env_prefix: str
    event_types: tuple[str, ...] = ()
    roles: tuple[str, ...] = ()
    config_schema: Mapping[str, Field] = field(default_factory=lambda: MappingProxyType({}))
    default_config: str = ""

    def __post_init__(self) -> None:
        if not _NAME.match(self.name):
            raise ValueError(f"domain name must be lowercase letters and digits: {self.name!r}")
        if not _PREFIX.match(self.env_prefix):
            raise ValueError(
                f"env_prefix must be uppercase letters and digits: {self.env_prefix!r}"
            )
        if not self.state_dir.startswith(".") or "/" in self.state_dir:
            raise ValueError(f"state_dir must be a hidden directory name: {self.state_dir!r}")
        for event_type in self.event_types:
            if not _EVENT_TYPE.match(event_type):
                raise ValueError(f"invalid event type name: {event_type!r}")
        for role in self.roles:
            if not _ROLE.match(role):
                raise ValueError(f"role names are lowercase words joined by hyphens: {role!r}")
            if role in CORE_ROLES:
                raise ValueError(f"{role!r} is a core role; domains do not redeclare it")
        if len(set(self.roles)) != len(self.roles):
            raise ValueError("duplicate role name")

    @property
    def all_roles(self) -> tuple[str, ...]:
        """Core roles followed by the domain's own."""
        return CORE_ROLES + self.roles

    def env(self, suffix: str) -> str:
        """The name of a domain environment variable, e.g. ``CODERSFORGE_ROLE``."""
        return f"{self.env_prefix}_{suffix}"
