# SPDX-License-Identifier: Apache-2.0
"""The examples stay valid: a core change that breaks a published example's
definition fails here, before a reader copies it."""

from __future__ import annotations

import importlib
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from teaimforge import charter
from teaimforge.domain import Domain

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.fixture
def pressroom() -> Iterator[Domain]:
    sys.path.insert(0, str(EXAMPLES / "pressroom" / "src"))
    try:
        domain = importlib.import_module("pressroom.domain").DOMAIN
        assert isinstance(domain, Domain)
        yield domain
    finally:
        sys.path.remove(str(EXAMPLES / "pressroom" / "src"))
        for name in [m for m in sys.modules if m == "pressroom" or m.startswith("pressroom.")]:
            del sys.modules[name]


def test_press_room_builds_on_this_core(pressroom: Domain) -> None:
    assert pressroom.roles == ("researcher", "writer", "editor")
    assert "PUBLISH" in pressroom.desk_only
    assert charter.text(pressroom).splitlines()[-1].endswith("a note in research/.")
