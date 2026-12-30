# SPDX-License-Identifier: Apache-2.0
"""What a domain plugin tells the core about itself (CORE.md §3)."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from .errors import ExitCode, ForgeError
from .schema import Field
from .versions import KEYS_WALL, RESERVED_PREFIXES, RESERVED_TYPES, TEAM_WALL, VERSIONED
from .workflow import BUILTIN_CHECKS, Check, Workflow, gate_kind_of

_NAME = re.compile(r"^[a-z][a-z0-9]*$")
_PREFIX = re.compile(r"^[A-Z][A-Z0-9]*$")
_EVENT_TYPE = re.compile(r"^[a-z][a-z0-9_]*$")
_ROLE = re.compile(r"^[a-z][a-z-]*$")
_ITEM_PREFIX = re.compile(r"^[A-Z]+$")
_GATE_KIND = re.compile(r"^[A-Z][A-Z0-9_]*$")

_RULING = re.compile(r"^[a-z][a-z_]*$")

#: Front-matter keys the core owns (CONTRACT §4); a domain's item schema adds others.
CORE_FRONT_MATTER = ("schema", "id", "title", "type", "state", "created")

#: Roles every domain has. The orchestrator is the main Claude Code session; the
#: operator is the human, and is never taken from an agent definition.
ORCHESTRATOR = "orchestrator"
OPERATOR = "operator"
#: Cron jobs and CI scripts: may post signals and read, nothing else; never an agent.
INTAKE = "intake"
CORE_ROLES: tuple[str, ...] = (ORCHESTRATOR, OPERATOR, INTAKE)
#: Where a decision can be made. A team may add remote channels of its own.
LOCAL_CHANNELS: tuple[str, ...] = ("tui", "console")
REMOTE_CHANNELS: tuple[str, ...] = ("claude-app", "slack", "ntfy")
#: The core's own ``limits``; a team adds its own with ``Domain.limits``.
CORE_LIMITS: tuple[str, ...] = (
    "tokens_per_item",
    "state_file_mb",
    "run_minutes",
    "run_tool_calls",
    "budget_mode",
)


@dataclass(frozen=True)
class Parent:
    """How an item type names its parent: the front-matter field and the types allowed.

    ``label`` titles the parent column in the ledger (default: the field name).
    ``required`` refuses to create the item without one.
    """

    field: str
    types: tuple[str, ...]
    required: bool = False
    label: str = ""

    @property
    def title(self) -> str:
        return self.label or self.field.replace("_", " ").capitalize()


@dataclass(frozen=True)
class ItemType:
    """A kind of work item: its name, ID prefix and where its primary file lives.

    ``path`` is relative to the state folder and contains ``{id}``. ``body`` is
    the new file's text after the front-matter; ``{id}`` and ``{title}`` are
    filled in.
    """

    name: str
    prefix: str
    path: str = "active/{id}/spec.md"
    initial_state: str = "INTAKE"
    body: str = "# {id} \u2014 {title}\n"
    parent: Parent | None = None

    def __post_init__(self) -> None:
        if not _NAME.match(self.name):
            raise ValueError(f"item type names are lowercase letters and digits: {self.name!r}")
        if not _ITEM_PREFIX.match(self.prefix):
            raise ValueError(f"item prefixes are uppercase letters: {self.prefix!r}")
        parts = self.path.split("/")
        if "{id}" not in self.path or self.path.startswith("/") or ".." in parts:
            raise ValueError(f"item path must be relative and contain {{id}}: {self.path!r}")


@dataclass(frozen=True)
class GateKind:
    """A kind of operator decision, with the rulings it can take.

    ``project`` gates are not on an item. ``item_types`` limits which items the
    gate can be opened on (empty: any). ``passing`` lists the rulings that
    satisfy a plain ``gate:KIND`` condition. The other tuples name rulings that
    need a ``note``, a ``review_by`` date (after today), or a ``party`` (who the
    risk is shared with or transferred to). ``revise_targets``, when set, must
    be given with ``revise``.
    """

    name: str
    rulings: tuple[str, ...]
    project: bool = False
    item_types: tuple[str, ...] = ()
    passing: tuple[str, ...] = ("accept",)
    revise_targets: tuple[str, ...] = ()
    note_required: tuple[str, ...] = ()
    review_required: tuple[str, ...] = ()
    party_required: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not _GATE_KIND.match(self.name):
            raise ValueError(f"gate kinds are upper-case: {self.name!r}")
        if not self.rulings or not all(_RULING.match(r) for r in self.rulings):
            raise ValueError(f"{self.name}: rulings are lower-case words joined by _")
        for label, names in (
            ("passing", self.passing),
            ("note_required", self.note_required),
            ("review_required", self.review_required),
            ("party_required", self.party_required),
        ):
            unknown = sorted(set(names) - set(self.rulings))
            if unknown:
                raise ValueError(f"{self.name}: {label} names unknown rulings {unknown}")
        if self.revise_targets and "revise" not in self.rulings:
            raise ValueError(f"{self.name}: revise targets without a revise ruling")


ANY_ROLE = "*"


@dataclass(frozen=True)
class Migration:
    """Upgrade one record of ``kind`` from ``from_version`` to ``from_version + 1``.

    ``kind`` is ``events``, ``front_matter`` or ``config``. ``apply`` gets a copy
    of the record and returns the upgraded record; the version key is set for
    it. An event's ``id``, ``ts`` and ``prev`` are kept whatever it returns.
    """

    kind: str
    from_version: int
    apply: Callable[[dict[str, Any]], dict[str, Any]]
    summary: str


def _lessons_became_insights(event: dict[str, Any]) -> dict[str, Any]:
    """Events v1 → v2: the core's ``lesson`` record is now an ``insight``."""
    if event.get("type") != "lesson":
        return event
    data = dict(event.get("data") or {})
    old = data.pop("lesson_id", None)
    if isinstance(old, str):
        data["insight_id"] = old.replace("LESSON-", "INSIGHT-", 1)
    return {**event, "type": "insight", "data": data}


def _forge_became_publish(config: dict[str, Any]) -> dict[str, Any]:
    """Config v1 → v2: the ``forge`` section is now ``publish``.

    It says where the team's work is published (a git host, an LMS), not which
    git host the project uses.
    """
    if "forge" not in config:
        return config
    if "publish" in config:
        raise ForgeError(
            ExitCode.DATA,
            "config_conflict",
            "config.yaml has both forge and publish; keep publish and remove forge",
        )
    out = {k: v for k, v in config.items() if k != "forge"}
    out["publish"] = config["forge"]
    return out


def _notify_unbuilt_removed(config: dict[str, Any]) -> dict[str, Any]:
    """Config v2 → v3: ``notify.digest`` and ``notify.adapters`` were never built."""
    notify = config.get("notify")
    if not isinstance(notify, dict):
        return config
    kept = {k: v for k, v in notify.items() if k not in ("digest", "adapters")}
    return {**config, "notify": kept}


#: Migrations the core itself needs, applied for every team.
CORE_MIGRATIONS = (
    Migration("events", 1, _lessons_became_insights, "lessons became insights"),
    Migration("config", 1, _forge_became_publish, "the forge section became publish"),
    Migration("config", 2, _notify_unbuilt_removed, "notify.digest and notify.adapters removed"),
)


@dataclass(frozen=True)
class Wall:
    """Something a role may not read or write (CONTRACT §9.1).

    ``applies_to`` lists restricted roles; ``*`` means every agent role (team
    roles, the orchestrator, and agents with no role), less ``exempt``. The
    operator is never restricted. Path patterns are relative to the repository
    root, or start with ``~/`` for the user's home; ``{state}`` is the state
    folder, ``{item}`` an item ID, ``*`` one path segment and ``**`` any depth.
    A pattern with ``{item}`` applies only while that item is in one of
    ``while_states`` (if given). ``item_types`` are item types the restricted
    roles may not write through the CLI.

    A wall can also name content an item points at. ``about`` lists item types;
    for each live item of those types (in ``while_states``, if given), patterns
    may use ``{field:NAME}`` (the item's field), ``{parent}`` (its parent's ID)
    and ``{parent.field:NAME}`` (its parent's field), and ``{item}`` is that
    item's own ID. If a value is missing, or is not a plain relative path, the
    pattern is skipped for that item: a missing value never widens a wall.
    """

    name: str
    applies_to: tuple[str, ...]
    exempt: tuple[str, ...] = ()
    read: tuple[str, ...] = ()
    write: tuple[str, ...] = ()
    item_types: tuple[str, ...] = ()
    while_states: tuple[str, ...] = ()
    reason: str = ""
    about: tuple[str, ...] = ()

    def restricts(self, role: str | None) -> bool:
        """Whether ``role`` (``None``: an agent with no role) is behind this wall."""
        if role == OPERATOR or (role is not None and role in self.exempt):
            return False
        return ANY_ROLE in self.applies_to or (role is not None and role in self.applies_to)


PLACEHOLDER = re.compile(r"\{([^{}]*)\}")
_FIELD_REF = re.compile(r"^(parent\.)?field:([a-z][a-z0-9_]*)$")


def placeholders(pattern: str) -> list[str]:
    """The ``{…}`` names in a wall pattern, in order."""
    return PLACEHOLDER.findall(pattern)


def field_ref(name: str) -> tuple[bool, str] | None:
    """``(of_parent, field)`` for ``field:X`` or ``parent.field:X``; else ``None``."""
    match = _FIELD_REF.match(name)
    return (bool(match.group(1)), match.group(2)) if match else None


def names_item(pattern: str) -> bool:
    """Whether a pattern is expanded per item (``about``), not matched as is."""
    return any(name == "parent" or field_ref(name) for name in placeholders(pattern))


@dataclass(frozen=True)
class MessageRule:
    """Who may message whom, and in which kinds (empty: every kind).

    ``*`` in ``sources`` or ``targets`` means any team role.
    """

    sources: tuple[str, ...]
    targets: tuple[str, ...]
    kinds: tuple[str, ...] = ()

    def allows(self, sender: str, to: str, kind: str) -> bool:
        return (
            (sender in self.sources or ANY_ROLE in self.sources)
            and (to in self.targets or ANY_ROLE in self.targets)
            and (not self.kinds or kind in self.kinds)
        )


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
    item_types: tuple[ItemType, ...] = ()
    item_schema: Mapping[str, Field] = field(default_factory=lambda: MappingProxyType({}))
    workflows: Mapping[str, Workflow] = field(default_factory=lambda: MappingProxyType({}))
    checks: Mapping[str, Check] = field(default_factory=lambda: MappingProxyType({}))
    gate_kinds: tuple[GateKind, ...] = ()
    desk_only: tuple[str, ...] = ()
    desk_only_item_types: tuple[str, ...] = ()
    severities: tuple[str, ...] = ("critical", "high", "medium", "low")
    finding_sources: tuple[str, ...] = ()
    no_accept_sources: tuple[str, ...] = ()
    message_rules: tuple[MessageRule, ...] = ()
    walls: tuple[Wall, ...] = ()
    archivers: tuple[str, ...] = ()  # team roles that may archive, beside the core roles
    migrations: tuple[Migration, ...] = ()
    #: The team's own ``limits`` settings, added to the core's (e.g. ``verify_cycles``).
    limits: Mapping[str, Field] = field(default_factory=lambda: MappingProxyType({}))
    #: state → one of the team's integer ``limits``: how many times an item may enter
    #: that state before a move into it is refused and escalated (never the operator).
    entry_limits: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    #: Remote channels the team adds (e.g. ``forge`` for rulings from a git host).
    channels: tuple[str, ...] = ()
    #: Actions the team must not take without a standing approval (``action:NAME``),
    #: e.g. ``restart-vm``. The core cannot take them; it records the check and the use.
    actions: tuple[str, ...] = ()
    #: The team's rules for its agents, given after the core's charter (``hook charter``).
    rules: tuple[str, ...] = ()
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
        names = [t.name for t in self.item_types]
        prefixes = [t.prefix for t in self.item_types]
        if len(set(names)) != len(names) or len(set(prefixes)) != len(prefixes):
            raise ValueError("item type names and prefixes must be unique")
        taken = sorted({*names, *prefixes} & (RESERVED_TYPES | RESERVED_PREFIXES))
        if taken:
            raise ValueError(f"item types use names the core reserves: {', '.join(taken)}")
        for item_type in self.item_types:
            parent = item_type.parent
            if parent is None:
                continue
            if parent.field not in self.item_schema:
                raise ValueError(
                    f"{item_type.name}: parent field {parent.field!r} is not in item_schema"
                )
            unknown = sorted(set(parent.types) - set(names)) if parent.types else ["(none)"]
            if unknown:
                raise ValueError(
                    f"{item_type.name}: parent types not item types: {', '.join(unknown)}"
                )
        clash = sorted(set(self.item_schema) & set(CORE_FRONT_MATTER))
        if clash:
            raise ValueError(f"item schema redefines core front-matter keys: {', '.join(clash)}")
        self._check_workflows()
        self._check_gates()
        self._check_findings()
        self._check_messages()
        self._check_walls()
        unknown = sorted(set(self.archivers) - set(self.roles))
        if unknown:
            raise ValueError(f"archivers: not domain roles: {', '.join(unknown)}")
        self._check_migrations()
        self._check_entry_limits()
        for action in self.actions:
            if not _ROLE.match(action):
                raise ValueError(f"action names are lowercase words joined by hyphens: {action!r}")
        for rule in self.rules:
            if not isinstance(rule, str) or not rule.strip():
                raise ValueError(f"rules are non-empty sentences: {rule!r}")

    def _check_entry_limits(self) -> None:
        clash = sorted(set(self.limits) & set(CORE_LIMITS))
        if clash:
            raise ValueError(f"limits {', '.join(clash)} are the core's")
        for name, spec in self.limits.items():
            if not _ROLE.match(name.replace("_", "-")):
                raise ValueError(f"limit names are lowercase words joined by _: {name!r}")
            if spec.kind != "int" or spec.default is None:
                raise ValueError(f"limit {name} must be an int with a default")
        states = {s for wf in self.workflows.values() for s in wf.states}
        for state, limit in self.entry_limits.items():
            if state not in states:
                raise ValueError(f"entry_limits: {state!r} is not a workflow state")
            if limit not in self.limits:
                known = ", ".join(self.limits) or "none declared"
                raise ValueError(
                    f"entry_limits: {limit!r} is not one of the team's limits ({known})"
                )
        taken = set(LOCAL_CHANNELS) | set(REMOTE_CHANNELS) | {"approval"}
        for channel in self.channels:
            if channel in taken or not _ROLE.match(channel):
                raise ValueError(f"channel {channel!r} is the core's or not a plain name")

    @property
    def all_migrations(self) -> tuple[Migration, ...]:
        """The core's migrations, then the team's."""
        return (*CORE_MIGRATIONS, *self.migrations)

    def _check_migrations(self) -> None:
        """Each kind's migrations form one unbroken chain ending at the current version."""
        for kind in sorted({m.kind for m in self.migrations}):
            if kind not in VERSIONED:
                raise ValueError(f"migrations: unknown kind {kind!r}")
            current = VERSIONED[kind][1]
            steps = sorted(m.from_version for m in self.all_migrations if m.kind == kind)
            if len(set(steps)) != len(steps):
                raise ValueError(f"migrations: two {kind} migrations from the same version")
            if steps != list(range(steps[0], current)) or steps[0] < 0:
                raise ValueError(
                    f"migrations: {kind} steps {steps} must run unbroken up to {current}"
                )

    def migration(self, kind: str, from_version: int) -> Migration | None:
        return next(
            (m for m in self.all_migrations if m.kind == kind and m.from_version == from_version),
            None,
        )

    @property
    def team_wall(self) -> Wall:
        """The core's wall: a team's state belongs to its own roles and the operator."""
        return Wall(
            TEAM_WALL,
            (ANY_ROLE,),
            exempt=tuple(self.all_roles),
            read=("{state}/**",),
            write=("{state}/**",),
            reason=f"{self.state_dir}/ belongs to {self.title}'s own roles",
        )

    @property
    def remote_channels(self) -> tuple[str, ...]:
        """Channels away from the desk: the core's and the team's."""
        return (*REMOTE_CHANNELS, *self.channels)

    @property
    def all_channels(self) -> tuple[str, ...]:
        return (*LOCAL_CHANNELS, *self.remote_channels)

    @property
    def keys_wall(self) -> Wall:
        """The core's wall around signing keys: no agent role reads or writes them."""
        return Wall(
            KEYS_WALL,
            (ANY_ROLE,),
            read=("{state}/.identity/**",),
            write=("{state}/.identity/**",),
            reason="signing keys are for the identity hook and the team's MCP server only",
        )

    @property
    def all_walls(self) -> tuple[Wall, ...]:
        """The core's walls (signing keys, the team's state), then the team's own walls."""
        return (self.keys_wall, self.team_wall, *self.walls)

    def _check_walls(self) -> None:
        names = [w.name for w in self.walls]
        if len(set(names)) != len(names):
            raise ValueError("duplicate wall name")
        for core in (TEAM_WALL, KEYS_WALL):
            if core in names:
                raise ValueError(f"wall name {core!r} is the core's")
        known = {*self.all_roles, ANY_ROLE}
        types = {t.name for t in self.item_types}
        for wall in self.walls:
            unknown = sorted(set((*wall.applies_to, *wall.exempt)) - known)
            if unknown or not wall.applies_to:
                raise ValueError(f"wall {wall.name}: unknown roles {', '.join(unknown)}")
            if not (wall.read or wall.write or wall.item_types):
                raise ValueError(f"wall {wall.name} denies nothing")
            bad_types = sorted(set(wall.item_types) - types)
            if bad_types:
                raise ValueError(f"wall {wall.name}: unknown item types {', '.join(bad_types)}")
            bad_about = sorted(set(wall.about) - types)
            if bad_about:
                raise ValueError(f"wall {wall.name}: unknown item types {', '.join(bad_about)}")
            for pattern in (*wall.read, *wall.write):
                if pattern.startswith("/") or ".." in pattern.split("/"):
                    raise ValueError(f"wall {wall.name}: {pattern!r} must be relative or ~/")
                self._check_placeholders(wall, pattern)

    def _check_placeholders(self, wall: Wall, pattern: str) -> None:
        for name in placeholders(pattern):
            ref = field_ref(name)
            if name in ("state", "item"):
                continue
            if name != "parent" and ref is None:
                raise ValueError(f"wall {wall.name}: unknown placeholder {{{name}}} in {pattern!r}")
            if not wall.about:
                raise ValueError(f"wall {wall.name}: {{{name}}} needs the item types in about")
            if ref is not None and ref[1] not in self.item_schema:
                raise ValueError(f"wall {wall.name}: no field {ref[1]!r} in the item schema")
            if name == "parent" or (ref is not None and ref[0]):
                orphans = [t for t in wall.about if self.item_type(t).parent is None]
                if orphans:
                    raise ValueError(
                        f"wall {wall.name}: {{{name}}} but {', '.join(orphans)} has no parent"
                    )

    def _check_messages(self) -> None:
        known = {*self.roles, ANY_ROLE}
        for rule in self.message_rules:
            unknown = sorted(set((*rule.sources, *rule.targets)) - known)
            if unknown or not rule.sources or not rule.targets:
                raise ValueError(f"message rule names unknown roles: {', '.join(unknown)}")

    def check_pairs_remove(self, entries: tuple[str, ...] | list[str]) -> None:
        """Every entry is ``from>to`` for a pair some rule allows."""
        for entry in entries:
            sender, sep, to = entry.partition(">")
            if (
                not sep
                or sender == to
                or not any(
                    (sender in r.sources or ANY_ROLE in r.sources)
                    and (to in r.targets or ANY_ROLE in r.targets)
                    for r in self.message_rules
                )
                or sender not in self.roles
                or to not in self.roles
            ):
                raise ValueError(f"pairs_remove entry {entry!r} is not an allowed from>to pair")

    def _check_findings(self) -> None:
        if not self.severities or len(set(self.severities)) != len(self.severities):
            raise ValueError("severities must be a non-empty list of distinct names")
        unknown = sorted(set(self.finding_sources) - set(self.roles))
        if unknown:
            raise ValueError(f"finding_sources: not domain roles: {', '.join(unknown)}")
        extra = sorted(set(self.no_accept_sources) - set(self.finding_sources))
        if extra:
            raise ValueError(f"no_accept_sources: not finding sources: {', '.join(extra)}")

    def _check_gates(self) -> None:
        names = [k.name for k in self.gate_kinds]
        if len(set(names)) != len(names):
            raise ValueError("duplicate gate kind")
        types = {t.name for t in self.item_types}
        unknown_desk = sorted(set(self.desk_only_item_types) - types)
        if unknown_desk:
            raise ValueError(f"desk_only_item_types: unknown item types {', '.join(unknown_desk)}")
        for kind in self.gate_kinds:
            unknown = sorted(set(kind.item_types) - types)
            if unknown:
                raise ValueError(f"{kind.name}: unknown item types {', '.join(unknown)}")
        self.check_desk_only(self.desk_only)
        if self.gate_kinds:
            checks = self.all_checks
            for wf in self.workflows.values():
                for cond in wf.all_conditions():
                    if checks[cond.name].is_gate and gate_kind_of(cond) not in names:
                        raise ValueError(f"{wf.type}: {cond} names no gate kind")

    def gate_kind(self, name: str) -> GateKind | None:
        """The gate kind called ``name``, if the domain declares it."""
        return next((k for k in self.gate_kinds if k.name == name), None)

    def check_desk_only(self, entries: tuple[str, ...] | list[str]) -> None:
        """Every entry is ``KIND`` or ``KIND-<severity>`` for a declared kind."""
        names = {k.name for k in self.gate_kinds}
        for entry in entries:
            kind = entry if entry in names else entry.rsplit("-", 1)[0]
            if kind not in names or (kind != entry and not entry[len(kind) + 1 :]):
                raise ValueError(f"desk_only entry {entry!r} is not a gate kind or KIND-severity")

    def _check_workflows(self) -> None:
        reused = sorted(set(self.checks) & set(BUILTIN_CHECKS))
        if reused:
            raise ValueError(f"checks reuse built-in names: {', '.join(reused)}")
        if not self.workflows:
            return
        types = {t.name: t for t in self.item_types}
        if set(self.workflows) != set(types):
            raise ValueError("every item type needs exactly one workflow")
        checks = self.all_checks
        for name, wf in self.workflows.items():
            if wf.initial != types[name].initial_state:
                raise ValueError(
                    f"{name}: workflow starts at {wf.initial} but the item type at "
                    f"{types[name].initial_state}"
                )
            for t in wf.transitions:
                for cond in t.requires:
                    if cond.name not in checks:
                        raise ValueError(f"{name}: unknown check {cond.name!r}")
                    try:
                        checks[cond.name].validate(cond.arg, self)
                    except ValueError as exc:
                        raise ValueError(f"{name}: {cond}: {exc}") from exc

    @property
    def all_checks(self) -> Mapping[str, Check]:
        """Built-in checks plus the domain's."""
        return {**BUILTIN_CHECKS, **self.checks}

    @property
    def parent_fields(self) -> tuple[str, ...]:
        """The front-matter fields that name a parent, in item-type order, without repeats."""
        return tuple(dict.fromkeys(t.parent.field for t in self.item_types if t.parent))

    @property
    def parent_title(self) -> str:
        """The ledger's parent column title: one shared label, or "Parent"."""
        titles = {t.parent.title for t in self.item_types if t.parent}
        return titles.pop() if len(titles) == 1 else "Parent"

    def parent_id(self, type_name: str, fields: Mapping[str, Any]) -> str | None:
        """The parent an item of ``type_name`` with ``fields`` names, if its type has one."""
        try:
            parent = self.item_type(type_name).parent
        except KeyError:
            return None
        value = fields.get(parent.field) if parent else None
        return value if isinstance(value, str) and value else None

    def item_type(self, name: str) -> ItemType:
        """The item type called ``name``; ``KeyError`` if there is none."""
        for item_type in self.item_types:
            if item_type.name == name:
                return item_type
        raise KeyError(name)

    @property
    def all_roles(self) -> tuple[str, ...]:
        """Core roles followed by the domain's own."""
        return CORE_ROLES + self.roles

    def env(self, suffix: str) -> str:
        """The name of a domain environment variable, e.g. ``CODERSFORGE_ROLE``."""
        return f"{self.env_prefix}_{suffix}"
