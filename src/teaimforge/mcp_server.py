# SPDX-License-Identifier: Apache-2.0
"""A team's MCP server: its commands as typed tools (:mod:`teaimforge.tools`).

Install with the ``mcp`` extra (``pip install 'teaimforge[mcp]'``). A team's
entry point is two lines::

    def main() -> None:
        serve(make_app())

and its plugin's ``.mcp.json`` starts it over stdio. The server finds the
project from its working folder, as the command line does. Tool results are the
command's JSON document; a refusal is an error result carrying the same
envelope the command line prints with ``--json``.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from . import tools
from .paths import find_root

if TYPE_CHECKING:  # pragma: no cover
    from .cli import App


def build(app: App, server: str = "", exclude: Sequence[str] = ()) -> Any:
    """The MCP server object for ``app`` (named ``server``, default the team's name)."""
    from mcp import types  # noqa: PLC0415 - optional dependency
    from mcp.server.lowlevel import Server  # noqa: PLC0415 - optional dependency

    name = server or app.domain.name
    offered = tools.specs(app, exclude)

    async def list_tools(_ctx: Any, _params: Any) -> Any:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=spec.name,
                    description=spec.description,
                    input_schema=spec.schema,
                    annotations=types.ToolAnnotations(read_only_hint=not spec.writes),
                )
                for spec in offered
            ]
        )

    async def call_tool(_ctx: Any, params: Any) -> Any:
        layout = find_root(app.domain)
        ok, document = tools.call(
            app, layout, name, params.name, params.arguments or {}, exclude=exclude
        )
        text = json.dumps(document, sort_keys=True, ensure_ascii=False)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=text)],
            structured_content=document,
            is_error=not ok,
        )

    return Server(
        name,
        version=app.version,
        instructions=f"{app.domain.title}: the {app.prog} commands as tools.",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


def serve(app: App, server: str = "", exclude: Sequence[str] = ()) -> None:  # pragma: no cover
    """Run the server over stdio until the client goes away."""
    import anyio  # noqa: PLC0415 - comes with mcp
    from mcp.server.stdio import stdio_server  # noqa: PLC0415 - optional dependency

    instance = build(app, server, exclude)

    async def main() -> None:
        async with stdio_server() as (read, write):
            await instance.run(read, write, instance.create_initialization_options())

    anyio.run(main)
