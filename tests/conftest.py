# SPDX-License-Identifier: Apache-2.0
"""Shared fixtures: a throwaway domain and an initialized project."""

from __future__ import annotations

from pathlib import Path

import pytest

from pluginforge.config import init_project
from pluginforge.domain import Domain
from pluginforge.events import EventStore
from pluginforge.paths import Layout
from pluginforge.schema import Field

TEST_DOMAIN = Domain(
    name="testforge",
    title="Testforge",
    state_dir=".testforge",
    env_prefix="TESTFORGE",
    event_types=("widget_made",),
    roles=("developer", "verifier"),
    config_schema={
        "widgets": Field(
            "section",
            children={
                "max": Field("int", default=3, minimum=1),
                "colors": Field("list", default=[], item=Field("str")),
            },
        ),
    },
    default_config="widgets:\n  max: 3\n",
)


@pytest.fixture
def domain() -> Domain:
    return TEST_DOMAIN


@pytest.fixture
def layout(tmp_path: Path, domain: Domain) -> Layout:
    return init_project(tmp_path, domain, "demo")


@pytest.fixture
def store(layout: Layout, domain: Domain) -> EventStore:
    return EventStore(layout, domain, lock_timeout=2.0)
