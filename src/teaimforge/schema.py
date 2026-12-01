# SPDX-License-Identifier: Apache-2.0
"""A small, strict schema for configuration: unknown keys are errors."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from .errors import ExitCode, ForgeError

Kind = Literal["str", "int", "bool", "duration", "enum", "list", "map", "section"]

_DURATION = re.compile(r"^(?:immediate|[1-9][0-9]*[mhd])$")
_DURATION_SECONDS = {"m": 60, "h": 3600, "d": 86400}


@dataclass(frozen=True)
class Field:
    """One configuration value.

    - ``section``: a mapping with known ``children``; unknown keys are errors.
    - ``map``: a mapping with free-form keys whose values match ``item``.
    - ``list``: a list whose elements match ``item``.

    ``nullable`` scalars also accept ``null``.
    """

    kind: Kind
    required: bool = False
    default: Any = None
    choices: tuple[str, ...] = ()
    children: Mapping[str, Field] | None = None
    item: Field | None = None
    minimum: int | None = None
    nullable: bool = False


def parse_duration(text: str) -> int | None:
    """Seconds for ``15m``/``2h``/``7d``; ``None`` for ``immediate``."""
    if not _DURATION.match(text):
        raise ValueError(f"not a duration: {text!r}")
    if text == "immediate":
        return None
    return int(text[:-1]) * _DURATION_SECONDS[text[-1]]


def _fail(path: str, message: str, reason: str = "config_invalid") -> ForgeError:
    return ForgeError(ExitCode.DATA, reason, f"{path}: {message}")


def validate(value: Any, spec: Field, path: str) -> Any:
    """Check ``value`` against ``spec``; return it with defaults filled in."""
    if spec.kind == "section":
        return _validate_section(value, spec, path)
    if spec.kind == "map":
        if not isinstance(value, dict):
            raise _fail(path, "must be a mapping")
        item = spec.item or Field("str")
        return {str(k): validate(v, item, f"{path}.{k}") for k, v in value.items()}
    if spec.kind == "list":
        if not isinstance(value, list):
            raise _fail(path, "must be a list")
        item = spec.item or Field("str")
        return [validate(v, item, f"{path}[{i}]") for i, v in enumerate(value)]
    return _validate_scalar(value, spec, path)


def _validate_section(value: Any, spec: Field, path: str) -> dict[str, Any]:
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise _fail(path, "must be a mapping")
    children = spec.children or {}
    unknown = sorted(str(k) for k in value if k not in children)
    if unknown:
        where = f"{path}.{unknown[0]}" if path else unknown[0]
        raise _fail(where, "unknown key", "config_unknown_key")
    result: dict[str, Any] = {}
    for key, child in children.items():
        where = f"{path}.{key}" if path else key
        if key in value:
            result[key] = validate(value[key], child, where)
        elif child.required:
            raise _fail(where, "is required")
        elif child.kind == "section":
            result[key] = _validate_section({}, child, where)
        else:
            result[key] = child.default
    return result


def _validate_scalar(value: Any, spec: Field, path: str) -> Any:
    if value is None and spec.nullable:
        return None
    if spec.kind == "bool":
        if not isinstance(value, bool):
            raise _fail(path, "must be true or false")
        return value
    if spec.kind == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise _fail(path, "must be an integer")
        if spec.minimum is not None and value < spec.minimum:
            raise _fail(path, f"must be at least {spec.minimum}")
        return value
    if not isinstance(value, str):
        raise _fail(path, "must be a string")
    if spec.kind == "enum" and value not in spec.choices:
        raise _fail(path, f"must be one of: {', '.join(spec.choices)}")
    if spec.kind == "duration" and not _DURATION.match(value):
        raise _fail(path, "must be a duration like 15m, 2h, 7d, or immediate")
    return value
