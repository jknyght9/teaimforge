# SPDX-License-Identifier: Apache-2.0
"""The ``__TEAM__`` command line: the core's commands for this team.

Add options to ``new``, filters to ``list`` and fields to ``show`` here; add
commands of the team's own with ``commands=(Command(...),)``.
"""

from __future__ import annotations

from collections.abc import Sequence

from teaimforge.cli import App

from __TEAM__ import __version__
from __TEAM__.domain import DOMAIN

APP = App(
    DOMAIN,
    version=__version__,
    description="__TITLE__: a team for Claude Code.",
    show_fields=("priority",),
)


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point. Returns the process exit code."""
    return APP.main(argv)
