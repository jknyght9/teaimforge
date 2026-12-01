# SPDX-License-Identifier: Apache-2.0
"""Domain definition, schema helpers, ULIDs, errors and output."""

from __future__ import annotations

import pytest

from teaimforge.domain import Domain
from teaimforge.errors import ExitCode, ForgeError
from teaimforge.output import Output
from teaimforge.schema import Field, parse_duration, validate
from teaimforge.ulid import is_ulid, new_ulid


def test_domain_env_names(domain: Domain) -> None:
    assert domain.env("ROLE") == "TESTFORGE_ROLE"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"name": "Bad"},
        {"env_prefix": "bad"},
        {"state_dir": "plain"},
        {"state_dir": ".a/b"},
        {"event_types": ("Bad-Type",)},
    ],
)
def test_domain_validation(kwargs: dict[str, object]) -> None:
    base: dict[str, object] = {
        "name": "okforge",
        "title": "Ok",
        "state_dir": ".okforge",
        "env_prefix": "OK",
    }
    base.update(kwargs)
    with pytest.raises(ValueError):
        Domain(**base)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("text", "seconds"),
    [("15m", 900), ("2h", 7200), ("7d", 604800), ("immediate", None)],
)
def test_parse_duration(text: str, seconds: int | None) -> None:
    assert parse_duration(text) == seconds


@pytest.mark.parametrize("text", ["0d", "5", "1w", "", "15 m"])
def test_parse_duration_rejects(text: str) -> None:
    with pytest.raises(ValueError):
        parse_duration(text)


@pytest.mark.parametrize(
    ("spec", "value"),
    [
        (Field("bool"), "yes"),
        (Field("int"), True),
        (Field("int"), "3"),
        (Field("str"), 3),
        (Field("map"), [1]),
        (Field("list"), {"a": 1}),
        (Field("section", children={}), [1]),
        (Field("list", item=Field("int")), ["a"]),
        (Field("map", item=Field("int")), {"a": "b"}),
    ],
)
def test_schema_type_errors(spec: Field, value: object) -> None:
    with pytest.raises(ForgeError) as exc:
        validate(value, spec, "key")
    assert exc.value.code == ExitCode.DATA


def test_schema_accepts_good_values() -> None:
    assert validate(True, Field("bool"), "k") is True
    assert validate({"a": "b"}, Field("map"), "k") == {"a": "b"}
    assert validate(["x"], Field("list"), "k") == ["x"]
    nested = Field("section", children={"inner": Field("section", children={})})
    assert validate(None, nested, "k") == {"inner": {}}


def test_ulid_shape_and_order() -> None:
    first = new_ulid(now_ms=1_000, randomness=0)
    second = new_ulid(now_ms=2_000, randomness=0)
    assert len(first) == 26
    assert is_ulid(first)
    assert first < second
    assert is_ulid(new_ulid())
    assert not is_ulid("not-a-ulid")


@pytest.mark.parametrize(("ms", "rand"), [(-1, 0), (1 << 48, 0), (0, 1 << 80), (0, -1)])
def test_ulid_ranges(ms: int, rand: int) -> None:
    with pytest.raises(ValueError):
        new_ulid(now_ms=ms, randomness=rand)


def test_error_envelope() -> None:
    err = ForgeError(ExitCode.REFUSED, "wall", "denied")
    assert err.envelope() == {"error": {"code": 2, "reason": "wall", "detail": "denied"}}


def test_output_modes(capsys: pytest.CaptureFixture[str]) -> None:
    Output(prog="testforge", json_mode=True).result({"ok": True}, "done")
    Output(prog="testforge").result({}, "done")
    Output(prog="testforge", quiet=True).result({}, "hidden")
    Output(prog="testforge").error(ForgeError(ExitCode.USAGE, "usage", "bad"))
    Output(prog="testforge", json_mode=True).error(ForgeError(ExitCode.USAGE, "usage", "bad"))
    out, err = capsys.readouterr()
    assert out.splitlines() == [
        '{"ok": true}',
        "done",
        '{"error": {"code": 1, "detail": "bad", "reason": "usage"}}',
    ]
    assert err == "testforge: bad [usage]\n"


@pytest.mark.parametrize(
    ("name", "prefix"), [("insight", "INS"), ("note", "INSIGHT"), ("thing", "LESSON"), ("x", "MSG")]
)
def test_teams_cannot_take_the_cores_names(domain: Domain, name: str, prefix: str) -> None:
    from dataclasses import replace  # noqa: PLC0415

    from teaimforge.domain import ItemType  # noqa: PLC0415

    with pytest.raises(ValueError, match="item types use names the core reserves"):
        replace(domain, item_types=(ItemType(name, prefix),))
