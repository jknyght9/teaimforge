# SPDX-License-Identifier: Apache-2.0
"""The ``pressroom-mcp`` server: the team's commands as typed MCP tools."""

from __future__ import annotations

from teaimforge.mcp_server import serve

from pressroom.cli import APP


def main() -> None:  # pragma: no cover - runs as a stdio server
    serve(APP)
