# SPDX-License-Identifier: Apache-2.0
"""Workflows: the state machine for each item type.

A domain ships its workflows as YAML and registers the named checks the YAML
refers to. The YAML says which transitions exist and what each one requires;
the checks are tested Python. A project may make a workflow stricter in
``config.yaml`` (extra requirements, or a state inserted into a transition),
never looser.

Every workflow also has two states of its own, unless it turns them off:
``PARKED`` (from any open state, back only to where it came from) and
``ABANDONED`` (from any open state, terminal). Both need a note.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any

import yaml

from .errors import ExitCode, ForgeError
from .schema import Field, validate

if TYPE_CHECKING:
    from .items import Item

PARKED = "PARKED"
ABANDONED = "ABANDONED"
RESERVED_STATES = (PARKED, ABANDONED)
WORKFLOW_SCHEMA_VERSION = 1

_STATE = re.compile(r"^[A-Z][A-Z_]*$")
_CONDITION = re.compile(r"^([a-z][a-z_]*)(?::(.+))?$")
_GATE_KIND = re.compile(r"^[A-Z][A-Z0-9_]*$")
_RULING = re.compile(r"^[a-z][a-z_]*$")


def gate_kind_of(cond: Condition) -> str:
    """The gate kind a gate condition names: ``G2`` for ``gate_revise:G2/spec``."""
    return re.split(r"[/=]", cond.arg or "", maxsplit=1)[0]


def _passing(ctx: CheckContext, kind: str) -> tuple[str, ...]:
    gate_kind = ctx.domain.gate_kind(kind) if ctx.domain is not None else None
    return gate_kind.passing if gate_kind is not None else ("accept",)


# ------------------------------------------------------------------ the model


@dataclass(frozen=True)
class Condition:
    """A named check and its argument: ``gate:G1``, ``field_in:severity=high``."""

    name: str
    arg: str | None = None

    @classmethod
    def parse(cls, text: str) -> Condition:
        match = _CONDITION.match(text)
        if not match:
            raise ValueError(f"{text!r} is not a condition like 'name' or 'name:argument'")
        return cls(match.group(1), match.group(2))

    def __str__(self) -> str:
        return self.name if self.arg is None else f"{self.name}:{self.arg}"


@dataclass(frozen=True)
class Transition:
    """One edge. ``via`` names the command that makes it; ``move`` refuses those."""

    source: str
    target: str
    requires: tuple[Condition, ...] = ()
    via: str | None = None


@dataclass(frozen=True)
class Workflow:
    """The state machine for one item type."""

    type: str
    initial: str
    terminal: tuple[str, ...]
    transitions: tuple[Transition, ...]
    park: bool = True
    abandon: bool = True
    abandon_requires: tuple[Condition, ...] = ()

    def all_conditions(self) -> tuple[Condition, ...]:
        """Every condition the workflow uses."""
        found = [c for t in self.transitions for c in t.requires]
        return tuple(dict.fromkeys((*found, *self.abandon_requires)))

    @property
    def states(self) -> tuple[str, ...]:
        """Declared states in first-seen order (without PARKED and ABANDONED)."""
        seen: dict[str, None] = {self.initial: None}
        for t in self.transitions:
            for state in (t.source, t.target):
                if state not in RESERVED_STATES:
                    seen.setdefault(state, None)
        return tuple(seen)

    def is_open(self, state: str) -> bool:
        """Whether ``state`` can still be worked on (and so parked or abandoned)."""
        return state not in self.terminal and state != ABANDONED

    def edges(self, source: str, target: str) -> tuple[Transition, ...]:
        """The alternatives for ``source → target``."""
        return tuple(t for t in self.transitions if t.source == source and t.target == target)

    def via_edges(self, via: str) -> tuple[Transition, ...]:
        """The transitions only the ``via`` command makes."""
        return tuple(t for t in self.transitions if t.via == via)

    def targets(self, source: str) -> tuple[str, ...]:
        """Where ``move`` can take an item from ``source``."""
        found: dict[str, None] = {}
        for t in self.transitions:
            if t.source == source and t.via is None:
                found.setdefault(t.target, None)
        if self.is_open(source) and source != PARKED:
            if self.park:
                found.setdefault(PARKED, None)
            if self.abandon:
                found.setdefault(ABANDONED, None)
        return tuple(found)


@dataclass(frozen=True)
class CheckContext:
    """What a check may look at: the item, the whole log, the config, and today."""

    item: Item
    events: Sequence[Mapping[str, Any]]
    config: Mapping[str, Any]
    today: date
    domain: Any = None


@dataclass(frozen=True)
class Outcome:
    """A check's answer. ``why`` says what is missing; ``gate`` names the gate that passed."""

    ok: bool
    why: str = ""
    gate: str | None = None
    unavailable: bool = False


def _no_argument(arg: str | None, _domain: Any) -> None:
    if arg is not None:
        raise ValueError("takes no argument")


@dataclass(frozen=True)
class Check:
    """A named condition: how to describe it, test it, and validate its argument."""

    label: Callable[[str | None], str]
    test: Callable[[CheckContext, str | None], Outcome]
    validate: Callable[[str | None, Any], None] = _no_argument
    is_gate: bool = False


def simple_check(label: str, test: Callable[[CheckContext], Outcome]) -> Check:
    """A check with no argument."""
    return Check(label=lambda _: label, test=lambda ctx, _: test(ctx))


def pending_check(label: str) -> Check:
    """A condition the forge cannot evaluate yet. It always refuses, and says why."""
    return Check(
        label=lambda _: label,
        test=lambda _ctx, _arg: Outcome(
            False, f"{label}: not recorded yet in this version", unavailable=True
        ),
    )


# ------------------------------------------------------------------ built-in checks


def gate_history(
    events: Sequence[Mapping[str, Any]], item_id: str, kind: str
) -> list[tuple[str, Mapping[str, Any] | None, bool]]:
    """Gates of ``kind`` on the item, oldest first: ``(gate_id, ruling_data, used)``.

    ``used`` is true once a ``state`` event has cited the gate: a gate authorizes
    one transition.
    """
    opened: list[str] = []
    rulings: dict[str, Mapping[str, Any]] = {}
    used: set[str] = set()
    for event in events:
        data = event.get("data", {})
        etype = event["type"]
        if etype == "gate_opened" and event.get("item") == item_id and data.get("kind") == kind:
            opened.append(data["gate"])
        elif etype == "gate_ruled" and "gate" in data:
            rulings.setdefault(data["gate"], data)
        elif etype == "state" and "gate" in data:
            used.add(data["gate"])
    return [(g, rulings.get(g), g in used) for g in opened]


def _latest_gate(ctx: CheckContext, kind: str) -> tuple[str, Mapping[str, Any]] | Outcome:
    history = gate_history(ctx.events, ctx.item.id, kind)
    if not history:
        return Outcome(False, f"no {kind} gate has been opened")
    gate_id, ruling, used = history[-1]
    if ruling is None:
        return Outcome(False, f"{gate_id} has not been ruled")
    if used:
        return Outcome(False, f"{gate_id} was already used; open a new {kind} gate")
    return gate_id, ruling


def _gate(ctx: CheckContext, arg: str | None) -> Outcome:
    latest = _latest_gate(ctx, str(arg))
    if isinstance(latest, Outcome):
        return latest
    gate_id, ruling = latest
    if ruling.get("ruling") in _passing(ctx, str(arg)):
        return Outcome(True, gate=gate_id)
    return Outcome(False, f"{gate_id} was ruled {ruling.get('ruling')}")


def _gate_ruled(ctx: CheckContext, arg: str | None) -> Outcome:
    kind, _, wanted = str(arg).partition("=")
    latest = _latest_gate(ctx, kind)
    if isinstance(latest, Outcome):
        return latest
    gate_id, ruling = latest
    if ruling.get("ruling") == wanted:
        return Outcome(True, gate=gate_id)
    return Outcome(False, f"{gate_id} was ruled {ruling.get('ruling')}, not {wanted}")


def _gate_pending(ctx: CheckContext, arg: str | None) -> Outcome:
    history = gate_history(ctx.events, ctx.item.id, str(arg))
    if history and history[-1][1] is None:
        return Outcome(True)
    return Outcome(False, f"no {arg} gate is waiting for a ruling")


def _gate_revise(ctx: CheckContext, arg: str | None) -> Outcome:
    kind, _, target = str(arg).partition("/")
    latest = _latest_gate(ctx, kind)
    if isinstance(latest, Outcome):
        return latest
    gate_id, ruling = latest
    if ruling.get("ruling") != "revise":
        return Outcome(False, f"{gate_id} was ruled {ruling.get('ruling')}, not revise")
    if target and ruling.get("revise_target") != target:
        return Outcome(False, f"{gate_id} was revised to {ruling.get('revise_target')}")
    return Outcome(True, gate=gate_id)


def _gate_if_opened(ctx: CheckContext, arg: str | None) -> Outcome:
    history = gate_history(ctx.events, ctx.item.id, str(arg))
    if not history:
        return Outcome(True)
    gate_id, ruling, _ = history[-1]
    if ruling is not None and ruling.get("ruling") in _passing(ctx, str(arg)):
        return Outcome(True)
    state = "has not been ruled" if ruling is None else f"was ruled {ruling.get('ruling')}"
    return Outcome(False, f"{gate_id} {state}")


def _field_in(ctx: CheckContext, arg: str | None) -> Outcome:
    name, _, values = str(arg).partition("=")
    allowed = values.split(",")
    actual = ctx.item.fields.get(name)
    if actual in allowed:
        return Outcome(True)
    return Outcome(False, f"{name} is {actual if actual is not None else 'not set'}")


def _children_in(ctx: CheckContext, arg: str | None) -> Outcome:
    """Every child is in one of the states; at least one child unless ``?`` ends the list."""
    from .items import children_of, fold  # noqa: PLC0415 - items imports this module

    text = str(arg)
    none_ok = text.endswith("?")
    wanted = set(text.rstrip("?").split(","))
    children = children_of(ctx.domain, fold(ctx.events, ctx.domain), ctx.item.id)
    if not children:
        return Outcome(True) if none_ok else Outcome(False, f"{ctx.item.id} has no children")
    archived_from = {
        e["item"]: e["data"].get("from")
        for e in ctx.events
        if e["type"] == "state" and "sha256" in e.get("data", {})
    }
    behind = [
        f"{c.id} is {state}"
        for c in children
        if (state := archived_from.get(c.id, c.state) if c.archived else c.state) not in wanted
    ]
    if behind:
        more = f" and {len(behind) - 3} more" if len(behind) > 3 else ""
        return Outcome(False, ", ".join(behind[:3]) + more)
    return Outcome(True)


def _check_gate_kind(arg: str | None, _domain: Any) -> None:
    if arg is None or not _GATE_KIND.match(arg):
        raise ValueError("needs a gate kind, like gate:G1")


def _check_revise(arg: str | None, _domain: Any) -> None:
    kind, _, target = (arg or "").partition("/")
    if not _GATE_KIND.match(kind) or (target and not re.match(r"^[a-z][a-z_]*$", target)):
        raise ValueError("needs a gate kind and optional target, like gate_revise:G2/requirements")


def _check_gate_ruled(arg: str | None, domain: Any) -> None:
    kind, sep, ruling = (arg or "").partition("=")
    if not sep or not _GATE_KIND.match(kind) or not _RULING.match(ruling):
        raise ValueError("needs a gate kind and ruling, like gate_ruled:RESPONSE=mitigate")
    gate_kind = domain.gate_kind(kind) if domain is not None and domain.gate_kinds else None
    if gate_kind is not None and ruling not in gate_kind.rulings:
        raise ValueError(f"{kind} has no ruling {ruling!r}")


def _check_field_in(arg: str | None, domain: Any) -> None:
    name, sep, values = (arg or "").partition("=")
    if not sep or not name or not values or "" in values.split(","):
        raise ValueError("needs field=value[,value…], like field_in:severity=critical,high")
    if domain is not None and name not in domain.item_schema:
        raise ValueError(f"{name!r} is not a front-matter field")


def _check_children_in(arg: str | None, domain: Any) -> None:
    states = (arg or "").rstrip("?").split(",")
    if not arg or "" in states or not all(_STATE.match(x) for x in states):
        raise ValueError(
            "needs states, like children_in:DONE,ABANDONED (end with ? if none is fine)"
        )
    if domain is not None and not domain.parent_fields:
        raise ValueError("no item type names a parent, so no item has children")


def _children_label(arg: str | None) -> str:
    text = str(arg)
    label = f"children {' or '.join(text.rstrip('?').split(','))}"
    return label + (" (if any)" if text.endswith("?") else "")


def _revise_label(arg: str | None) -> str:
    kind, _, target = str(arg).partition("/")
    return f"{kind} revise" + (f" ({target})" if target else "")


def _field_label(arg: str | None) -> str:
    name, _, values = str(arg).partition("=")
    return f"{name} {' or '.join(values.split(','))}"


#: Checks every domain has. A domain's own checks may not reuse these names.
BUILTIN_CHECKS: Mapping[str, Check] = {
    "gate": Check(lambda a: f"{a} accept", _gate, _check_gate_kind, is_gate=True),
    "gate_revise": Check(_revise_label, _gate_revise, _check_revise, is_gate=True),
    "gate_ruled": Check(
        lambda a: f"{str(a).partition('=')[0]} ruled {str(a).partition('=')[2]}",
        _gate_ruled,
        _check_gate_ruled,
        is_gate=True,
    ),
    "gate_pending": Check(
        lambda a: f"new {a} gate opened", _gate_pending, _check_gate_kind, is_gate=True
    ),
    "gate_if_opened": Check(
        lambda a: f"{a} passed (if opened)", _gate_if_opened, _check_gate_kind, is_gate=True
    ),
    "field_in": Check(_field_label, _field_in, _check_field_in),
    "children_in": Check(_children_label, _children_in, _check_children_in),
}


# ------------------------------------------------------------------ loading


_TRANSITION = Field(
    "section",
    children={
        "from": Field("str", required=True),
        "to": Field("str", required=True),
        "requires": Field("list", default=[], item=Field("str")),
        "via": Field("str", nullable=True),
    },
)
_FILE = Field(
    "section",
    children={
        "schema": Field("int", required=True, minimum=1),
        "workflows": Field(
            "map",
            item=Field(
                "section",
                children={
                    "initial": Field("str", required=True),
                    "terminal": Field("list", required=True, item=Field("str")),
                    "park": Field("bool", default=True),
                    "abandon": Field("bool", default=True),
                    "abandon_requires": Field("list", default=[], item=Field("str")),
                    "transitions": Field("list", required=True, item=_TRANSITION),
                },
            ),
        ),
    },
)

#: The ``workflows`` key of ``config.yaml``: stricter-only changes, per item type.
OVERRIDES_SCHEMA = Field(
    "map",
    default={},
    item=Field(
        "section",
        children={
            "require": Field(
                "list",
                default=[],
                item=Field(
                    "section",
                    children={
                        "from": Field("str", required=True),
                        "to": Field("str", required=True),
                        "requires": Field("list", required=True, item=Field("str")),
                    },
                ),
            ),
            "insert": Field(
                "list",
                default=[],
                item=Field(
                    "section",
                    children={
                        "state": Field("str", required=True),
                        "between": Field("list", required=True, item=Field("str")),
                        "requires": Field("list", default=[], item=Field("str")),
                    },
                ),
            ),
        },
    ),
)


def _conditions(
    texts: Sequence[str], checks: Mapping[str, Check], domain: Any
) -> tuple[Condition, ...]:
    out = []
    for text in texts:
        cond = Condition.parse(text)
        check = checks.get(cond.name)
        if check is None:
            raise ValueError(f"unknown check {cond.name!r}")
        try:
            check.validate(cond.arg, domain)
        except ValueError as exc:
            raise ValueError(f"{text}: {exc}") from exc
        kinds = {k.name for k in getattr(domain, "gate_kinds", ())}
        if kinds and check.is_gate and gate_kind_of(cond) not in kinds:
            raise ValueError(f"{text}: no such gate kind")
        out.append(cond)
    if len(set(out)) != len(out):
        raise ValueError("a condition is listed twice")
    return tuple(out)


def _check_shape(wf: Workflow) -> None:
    """States are well-formed, reachable, and no open state is a dead end."""
    for state in (
        wf.initial,
        *wf.terminal,
        *(s for t in wf.transitions for s in (t.source, t.target)),
    ):
        if not _STATE.match(state):
            raise ValueError(f"state names are upper-case words joined by _: {state!r}")
    if wf.initial in RESERVED_STATES:
        raise ValueError(f"{wf.initial} cannot be the initial state")
    seen: set[tuple[str, str, tuple[Condition, ...], str | None]] = set()
    for t in wf.transitions:
        if t.target in RESERVED_STATES:
            raise ValueError(f"{t.source} → {t.target}: {t.target} transitions are built in")
        if t.source == PARKED or (t.source == ABANDONED and t.via is None):
            raise ValueError(f"{t.source} → {t.target}: only a 'via' command may leave {t.source}")
        if t.source == t.target:
            raise ValueError(f"{t.source} → {t.target}: a state cannot move to itself")
        key = (t.source, t.target, t.requires, t.via)
        if key in seen:
            raise ValueError(f"{t.source} → {t.target} is listed twice")
        seen.add(key)
    states = set(wf.states)
    for state in wf.terminal:
        if state not in states:
            raise ValueError(f"terminal state {state} has no transitions into it")
        if any(t.source == state and t.via is None for t in wf.transitions):
            raise ValueError(f"terminal state {state} has a 'move' transition out of it")
    for state in states - set(wf.terminal):
        if not any(t.source == state and t.via is None for t in wf.transitions):
            raise ValueError(f"{state} is not terminal but has no way out")
    reached, frontier = {wf.initial}, [wf.initial]
    while frontier:
        here = frontier.pop()
        for t in wf.transitions:
            if t.source == here and t.target not in reached:
                reached.add(t.target)
                frontier.append(t.target)
    if wf.abandon:
        reached |= {t.target for t in wf.transitions if t.source == ABANDONED}
    unreached = sorted(states - reached)
    if unreached:
        raise ValueError(f"unreachable from {wf.initial}: {', '.join(unreached)}")


def load_workflows(
    text: str, where: str, checks: Mapping[str, Check], domain: Any = None
) -> dict[str, Workflow]:
    """Parse and check a domain's workflow file. Any mistake is a ``ValueError``."""
    try:
        raw = validate(yaml.safe_load(text), _FILE, "")
    except (ForgeError, yaml.YAMLError) as exc:
        detail = exc.detail if isinstance(exc, ForgeError) else str(exc)
        raise ValueError(f"{where}: {detail}") from exc
    if raw["schema"] != WORKFLOW_SCHEMA_VERSION:
        raise ValueError(f"{where}: unsupported workflow schema {raw['schema']}")
    out: dict[str, Workflow] = {}
    for type_name, spec in raw["workflows"].items():
        try:
            transitions = tuple(
                Transition(t["from"], t["to"], _conditions(t["requires"], checks, domain), t["via"])
                for t in spec["transitions"]
            )
            wf = Workflow(
                type=type_name,
                initial=spec["initial"],
                terminal=tuple(spec["terminal"]),
                transitions=transitions,
                park=spec["park"],
                abandon=spec["abandon"],
                abandon_requires=_conditions(spec["abandon_requires"], checks, domain),
            )
            if wf.abandon_requires and not wf.abandon:
                raise ValueError("abandon_requires with abandon: false")
            _check_shape(wf)
        except ValueError as exc:
            raise ValueError(f"{where}: {type_name}: {exc}") from exc
        out[type_name] = wf
    return out


def apply_overrides(
    workflows: Mapping[str, Workflow],
    overrides: Mapping[str, Any],
    checks: Mapping[str, Check],
    domain: Any = None,
) -> dict[str, Workflow]:
    """A project's stricter workflows (CONTRACT §6). Mistakes are DATA errors.

    ``require`` adds conditions to every alternative of an existing transition.
    ``insert`` puts a new state into an existing transition A → B: A → NEW gets
    the given requirements and NEW → B keeps A → B's. Neither can add a way
    around a requirement, so the result is never looser than the original.
    """
    out = dict(workflows)
    for type_name, spec in overrides.items():
        where = f"workflows.{type_name}"
        if type_name not in out:
            raise _override_error(where, f"no workflow for item type {type_name!r}")
        wf = out[type_name]
        transitions = list(wf.transitions)
        for i, rule in enumerate(spec.get("require", [])):
            path = f"{where}.require[{i}]"
            hits = [
                n
                for n, t in enumerate(transitions)
                if (t.source, t.target) == (rule["from"], rule["to"]) and t.via is None
            ]
            if not hits:
                raise _override_error(path, f"{rule['from']} → {rule['to']} is not a transition")
            extra = _override_conditions(rule["requires"], checks, domain, path)
            for n in hits:
                t = transitions[n]
                merged = t.requires + tuple(c for c in extra if c not in t.requires)
                transitions[n] = Transition(t.source, t.target, merged, t.via)
        for i, rule in enumerate(spec.get("insert", [])):
            path = f"{where}.insert[{i}]"
            between = rule["between"]
            if len(between) != 2:
                raise _override_error(path, "between takes two states: [FROM, TO]")
            source, target = between
            new = rule["state"]
            if (
                not _STATE.match(new)
                or new in RESERVED_STATES
                or new in {s for t in transitions for s in (t.source, t.target)}
            ):
                raise _override_error(path, f"{new!r} must be a new upper-case state name")
            edges = [
                t for t in transitions if (t.source, t.target) == (source, target) and t.via is None
            ]
            if not edges:
                raise _override_error(path, f"{source} → {target} is not a transition")
            first = _override_conditions(rule["requires"], checks, domain, path)
            transitions = [t for t in transitions if t not in edges]
            transitions.append(Transition(source, new, first))
            transitions.extend(Transition(new, target, t.requires) for t in edges)
        changed = Workflow(
            wf.type, wf.initial, wf.terminal, tuple(transitions), wf.park, wf.abandon
        )
        try:
            _check_shape(changed)
        except ValueError as exc:  # pragma: no cover - the two operations preserve shape
            raise _override_error(where, str(exc)) from exc
        out[type_name] = changed
    return out


def _override_conditions(
    texts: Sequence[str], checks: Mapping[str, Check], domain: Any, path: str
) -> tuple[Condition, ...]:
    try:
        return _conditions(texts, checks, domain)
    except ValueError as exc:
        raise _override_error(path, str(exc)) from exc


def _override_error(path: str, message: str) -> ForgeError:
    return ForgeError(ExitCode.DATA, "config_invalid", f"{path}: {message}")


# ------------------------------------------------------------------ deciding a move


@dataclass(frozen=True)
class Decision:
    """The result of asking whether an item may move."""

    allowed: bool
    reason: str = ""  # error reason code when refused
    detail: str = ""
    gate: str | None = None


def label(cond: Condition, checks: Mapping[str, Check]) -> str:
    """Human words for a condition: ``G1 accept``, ``findings open``."""
    return checks[cond.name].label(cond.arg)


def decide(  # noqa: PLR0913 - the item, where it is and where it goes, plus context
    wf: Workflow,
    ctx: CheckContext,
    current: str,
    target: str,
    *,
    checks: Mapping[str, Check],
    parked_from: str | None = None,
    via: str | None = None,
) -> Decision:
    """Whether ``ctx.item`` may move from ``current`` to ``target``, and why not.

    With ``via``, only that command's edges count: this is how a command such as
    ``archive`` asks for the transition ``move`` refuses with ``use_command``.
    """
    arrow = f"{current} → {target}"
    if via is not None:
        own = [e for e in wf.edges(current, target) if e.via == via]
        if not own:
            return Decision(False, "transition_not_allowed", f"{arrow} is not made by {via}")
        return _first_passing(own, ctx, checks, arrow)
    if target not in (*wf.states, *RESERVED_STATES):
        return Decision(
            False, "unknown_state", f"{target} is not a {wf.type} state: {', '.join(wf.states)}"
        )
    if (
        target == ABANDONED
        and wf.abandon_requires
        and (current == PARKED or target in wf.targets(current))
    ):
        return _first_passing(
            [Transition(current, ABANDONED, wf.abandon_requires)], ctx, checks, arrow
        )
    if current == PARKED:
        if target == parked_from or (target == ABANDONED and wf.abandon):
            return Decision(True)
        return Decision(
            False,
            "transition_not_allowed",
            f"a parked item returns to {parked_from} or is abandoned",
        )
    if target in RESERVED_STATES:
        if target in wf.targets(current):
            return Decision(True)
        return Decision(False, "transition_not_allowed", f"{arrow} is not allowed")
    edges = wf.edges(current, target)
    if not edges:
        options = ", ".join(wf.targets(current)) or "none"
        return Decision(
            False, "transition_not_allowed", f"{arrow} is not allowed. From {current}: {options}"
        )
    movable = [e for e in edges if e.via is None]
    if not movable:
        return Decision(False, "use_command", f"{arrow} happens through '{edges[0].via}', not move")
    return _first_passing(movable, ctx, checks, arrow)


def _first_passing(
    edges: Sequence[Transition], ctx: CheckContext, checks: Mapping[str, Check], arrow: str
) -> Decision:
    """Allow the first alternative whose requirements all pass; else explain them all."""
    failures: list[list[tuple[Condition, Outcome]]] = []
    for edge in edges:
        results = [(c, checks[c.name].test(ctx, c.arg)) for c in edge.requires]
        missing = [(c, o) for c, o in results if not o.ok]
        if not missing:
            gate = next((o.gate for _, o in results if o.gate), None)
            return Decision(True, gate=gate)
        failures.append(missing)
    detail = f"{arrow} needs " + "; or ".join(
        ", ".join(f"{label(c, checks)} ({o.why})" for c, o in alt) for alt in failures
    )
    if any(all(checks[c.name].is_gate for c, _ in alt) for alt in failures):
        reason = "gate_not_ruled"
    elif any(not any(o.unavailable for _, o in alt) for alt in failures):
        reason = "condition_unmet"
    else:
        reason = "condition_unavailable"
    return Decision(False, reason, detail)


# ------------------------------------------------------------------ documentation


def to_mermaid(wf: Workflow, checks: Mapping[str, Check]) -> str:
    """A ``stateDiagram-v2`` for the docs. PARKED and ABANDONED are left out."""
    lines = ["stateDiagram-v2", f"    [*] --> {wf.initial}"]
    for t in wf.transitions:
        if t.source in RESERVED_STATES:
            continue
        words = [label(c, checks) for c in t.requires]
        if t.via:
            words.append(f"via {t.via}")
        suffix = f": {' and '.join(words)}" if words else ""
        lines.append(f"    {t.source} --> {t.target}{suffix}")
    lines.extend(
        f"    {state} --> [*]"
        for state in wf.terminal
        if not any(t.source == state for t in wf.transitions)
    )
    return "\n".join(lines)


def to_markdown(
    workflows: Mapping[str, Workflow], checks: Mapping[str, Check], titles: Mapping[str, str]
) -> str:
    """One section per workflow: a diagram and a table of conditioned transitions."""
    parts: list[str] = []
    for type_name, wf in workflows.items():
        parts.append(f"#### {titles.get(type_name, type_name)}\n")
        parts.append("```mermaid\n" + to_mermaid(wf, checks) + "\n```\n")
        extras = []
        if not wf.park:
            extras.append("cannot be parked")
        if not wf.abandon:
            extras.append("cannot be abandoned")
        if extras:
            parts.append(f"This type {' and '.join(extras)}.\n")
        if wf.abandon_requires:
            words = " and ".join(label(c, checks) for c in wf.abandon_requires)
            parts.append(f"Abandoning needs {words}.\n")
        rows = [t for t in wf.transitions if t.requires]
        if rows:
            parts.append("| From | To | Requires (all of) |\n|---|---|---|")
            parts.extend(
                f"| {t.source} | {t.target} | "
                f"{'; '.join(f'`{c}` — {label(c, checks)}' for c in t.requires)} |"
                for t in rows
            )
            parts.append("")
    return "\n".join(parts).rstrip("\n") + "\n"
