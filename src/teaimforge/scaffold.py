# SPDX-License-Identifier: Apache-2.0
"""``teaimforge new-team``: a working team plugin to start from.

The new team is a Python package with a domain, workflows, a command line and
an MCP server, and a Claude Code plugin around it: agents for its roles, the
hooks (identity, walls, notifications, session end) and the server's
``.mcp.json``. Its tests pass as generated, and its CI and publishing workflows
match the core's. It depends on this minor release of teaimforge.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path

from . import __version__
from .errors import ExitCode, ForgeError

TEMPLATE = "templates/team"
#: Template files stored under another name (a real ``.gitignore`` would act on
#: the core's own repository).
RENAMED = {"gitignore": ".gitignore"}
_NAME = re.compile(r"^[a-z][a-z0-9]{1,30}$")
_RESERVED = frozenset({"teaimforge", "test", "tests", "mcp", "src"})


def core_pin(version: str = __version__) -> str:
    """``>=0.22,<0.23``: this minor release and its fixes."""
    major, minor = (int(part) for part in version.split(".")[:2])
    return f">={major}.{minor},<{major}.{minor + 1}"


def _walk(node: Traversable, prefix: str = "") -> list[tuple[str, Traversable]]:
    found = []
    for child in sorted(node.iterdir(), key=lambda c: c.name):
        if child.name == "__pycache__":
            continue
        path = f"{prefix}{child.name}"
        if child.is_dir():
            found.extend(_walk(child, path + "/"))
        else:
            found.append((path, child))
    return found


def render(name: str, title: str) -> dict[str, str]:
    """The new team's files: relative path to content."""
    if not _NAME.match(name) or name in _RESERVED:
        raise ForgeError(
            ExitCode.USAGE,
            "invalid_name",
            f"{name!r}: a team's name is 2-31 lowercase letters and digits, starting with "
            "a letter (it is the command, the package and the plugin)",
        )
    if not title.strip() or len(title.strip()) > 40 or "\n" in title or '"' in title:
        raise ForgeError(
            ExitCode.USAGE, "invalid_title", "a title is one line of 1-40 characters, no quotes"
        )
    values = {
        "__TEAM__": name,
        "__TITLE__": title.strip(),
        "__PREFIX__": name.upper(),
        "__CORE__": core_pin(),
    }
    out = {}
    for stored, node in _walk(files("teaimforge").joinpath(TEMPLATE)):
        head, _, tail = stored.rpartition("/")
        path = f"{head}/{RENAMED.get(tail, tail)}" if head else RENAMED.get(tail, tail)
        text = node.read_text(encoding="utf-8")
        for token, value in values.items():
            path = path.replace(token, value)
            text = text.replace(token, value)
        out[path] = text
    return out


def new_team(name: str, title: str | None, parent: Path) -> Path:
    """Write the team into ``parent/name``, which must not exist or be empty."""
    target = parent / name
    if target.exists() and any(target.iterdir()):
        raise ForgeError(ExitCode.CONFLICT, "not_empty", f"{target} already has files in it")
    content = render(name, title or name.capitalize())
    for path, text in content.items():
        dest = target / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")
    return target


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="teaimforge", description="The teaimforge core.")
    parser.add_argument("--version", action="version", version=f"teaimforge {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    new = sub.add_parser("new-team", help="start a new team plugin")
    new.add_argument("name", help="the team's command, package and plugin name, e.g. acme")
    new.add_argument("--title", help="the team's display name (default: the name)")
    new.add_argument("--dir", default=".", help="where to create it (default: here)")
    args = parser.parse_args(argv)
    try:
        target = new_team(args.name, args.title, Path(args.dir))
    except ForgeError as err:
        print(f"teaimforge: {err.detail} [{err.reason}]", file=sys.stderr)
        return int(err.code)
    print(
        f"Created {target}\n"
        f"Next: cd {target} && pip install -e '.[dev]' && pytest\n"
        f"Then shape the team in src/{args.name}/domain.py and workflows.yaml."
    )
    return 0
