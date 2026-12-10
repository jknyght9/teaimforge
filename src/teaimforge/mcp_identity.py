# SPDX-License-Identifier: Apache-2.0
"""Signed identity for a team's own MCP tools.

The command line learns who is calling from the identity hook, which rewrites
the command to pin the caller's role. An MCP call reaches a team's server with
only its arguments, so the identity hook does the same job another way: on
every call to one of this team's MCP tools it removes any identity the caller
put in the arguments and adds ``teaim_identity``, signed with HMAC-SHA256
under a key for this session. The server verifies it before doing anything.

A signature is bound to one call: the tool, a hash of the other arguments, the
role and session, a time (valid for ``WINDOW`` seconds) and the call's
``tool_use_id``, which may be used once. If the hook is not running, nothing is
signed and every write is refused: it fails closed. A call without a valid
identity may still use read-only tools, as the command line allows read-only
commands without a role. Every refused write is recorded as an
``identity_rejected`` event.

Keys live in ``<state>/.identity/<session>.key`` (mode 0600). The folder is
not committed, not backed up, and walled from every agent role; keys older
than a day are purged when a new one is minted. The operator and the intake
role are never signed: they act through the console, not through agents.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import secrets
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .domain import INTAKE, OPERATOR, ORCHESTRATOR, Domain
from .errors import ExitCode, ForgeError
from .events import EventStore, utc_timestamp
from .identity import _SESSION, HookDecision, Identity
from .paths import Layout

FIELD = "teaim_identity"
KEY_DIR = ".identity"
WINDOW = 60  # seconds a signature stays valid
KEY_LIFE = timedelta(days=1)
SCHEME = "hmac-sha256"


def team_tool(domain: Domain, tool_name: str) -> bool:
    """Whether ``tool_name`` is one of this team's own MCP tools.

    A plugin's server tools are ``mcp__plugin_<plugin>_<server>__<tool>``; a server
    configured in the project is ``mcp__<server>__<tool>``. Both are this team's
    when the plugin or the server carries the team's name.
    """
    return tool_name.startswith((f"mcp__plugin_{domain.name}_", f"mcp__{domain.name}__"))


# ------------------------------------------------------------------ keys


def _key_dir(layout: Layout) -> Path:
    return layout.state / KEY_DIR


def _key_path(layout: Layout, session: str) -> Path:
    if not _SESSION.match(session):
        raise ForgeError(ExitCode.USAGE, "invalid_session", f"not a session ID: {session!r}")
    return _key_dir(layout) / f"{session}.key"


def session_key(
    layout: Layout, session: str, *, mint: bool = False, now: datetime | None = None
) -> bytes | None:
    """This session's key; minted (and stale keys purged) when ``mint`` and absent."""
    path = _key_path(layout, session)
    try:
        return bytes.fromhex(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        if not mint:
            return None
    folder = _key_dir(layout)
    folder.mkdir(mode=0o700, exist_ok=True)
    _ignore(layout)
    _purge(folder, now or datetime.now(UTC))
    key = secrets.token_bytes(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(key.hex())
    return key


def _ignore(layout: Layout) -> None:
    """Make sure the state repository never commits keys (older projects lack the line)."""
    ignore = layout.state / ".gitignore"
    try:
        text = ignore.read_text(encoding="utf-8")
    except OSError:
        return
    if f"{KEY_DIR}/" not in text.split():
        ignore.write_text(text + ("" if text.endswith("\n") else "\n") + f"{KEY_DIR}/\n")


def _purge(folder: Path, now: datetime) -> None:
    for path in folder.iterdir():
        try:
            age = now - datetime.fromtimestamp(path.stat().st_mtime, UTC)
        except OSError:  # pragma: no cover - removed between listing and stat
            continue
        if age > KEY_LIFE:
            path.unlink(missing_ok=True)


def end_session(layout: Layout, session: str) -> None:
    """Remove a session's key and replay record (SessionEnd)."""
    for suffix in (".key", ".seen"):
        (_key_dir(layout) / f"{session}{suffix}").unlink(missing_ok=True)


# ------------------------------------------------------------------ signing


def _args_hash(args: Mapping[str, Any]) -> str:
    rest = {k: v for k, v in args.items() if k != FIELD}
    text = json.dumps(rest, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def _payload(field: Mapping[str, Any], tool: str, args: Mapping[str, Any]) -> bytes:
    body = {
        "role": field.get("role"),
        "session": field.get("session"),
        "ts": field.get("ts"),
        "call": field.get("call"),
        "tool": tool,
        "args": _args_hash(args),
    }
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def sign_call(  # noqa: PLR0913, PLR0917 - one call's context
    layout: Layout,
    role: str,
    session: str,
    tool: str,
    args: Mapping[str, Any],
    call: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """The arguments to send: the caller's, less any identity it set, plus a signed one."""
    if role in (OPERATOR, INTAKE):
        raise ForgeError(
            ExitCode.INTERNAL, "unsignable_role", f"{role} never acts through an agent's tools"
        )
    key = session_key(layout, session, mint=True, now=now)
    if key is None:  # pragma: no cover - mint=True always returns a key
        raise ForgeError(ExitCode.INTERNAL, "no_key", "could not mint a session key")
    field: dict[str, Any] = {
        "role": role,
        "session": session,
        "ts": utc_timestamp(now or datetime.now(UTC)),
        "call": call,
    }
    clean = {k: v for k, v in args.items() if k != FIELD}
    digest = hmac.new(key, _payload(field, tool, clean), hashlib.sha256).hexdigest()
    field["sig"] = f"{SCHEME}:{digest}"
    return {**clean, FIELD: field}


def _refuse(reason: str, detail: str) -> ForgeError:
    return ForgeError(ExitCode.REFUSED, reason, detail)


def verify_call(
    domain: Domain,
    layout: Layout,
    tool: str | Sequence[str],
    args: Mapping[str, Any],
    now: datetime | None = None,
) -> Identity:
    """The caller's identity, if the hook signed this exact call; else refuse.

    ``tool`` is the tool's full name as Claude calls it, or the names it may go by
    (a server cannot tell whether it was installed by a plugin or a project).

    Checks, in order: the field is there and well formed; the session has a key;
    the signature matches this tool and these arguments; it is fresh; the call
    has not been seen before; the role is one of the team's.
    """
    names = (tool,) if isinstance(tool, str) else tuple(tool)
    field = args.get(FIELD)
    if not isinstance(field, Mapping):
        raise _refuse(
            "identity_missing",
            f"{names[0]} needs an identity from the identity hook; is the {domain.title} plugin's "
            "hook installed?",
        )
    values = [field.get(k) for k in ("role", "session", "ts", "call", "sig")]
    if not all(isinstance(v, str) and v for v in values):
        raise _refuse("identity_invalid", "the identity field is malformed")
    role, session, ts, call, sig = (str(v) for v in values)
    if not _SESSION.match(session):
        raise _refuse("identity_invalid", "the identity's session is malformed")
    key = session_key(layout, session)
    if key is None:
        raise _refuse("identity_invalid", f"no key for session {session}")
    expected = [
        f"{SCHEME}:" + hmac.new(key, _payload(field, name, args), hashlib.sha256).hexdigest()
        for name in names
    ]
    if not any(hmac.compare_digest(sig, e) for e in expected):
        raise _refuse("identity_invalid", "the identity's signature does not match this call")
    try:
        signed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        raise _refuse("identity_invalid", "the identity's time is malformed") from None
    moment = now or datetime.now(UTC)
    if not timedelta(seconds=-5) <= moment - signed <= timedelta(seconds=WINDOW):
        raise _refuse("identity_expired", f"the identity is older than {WINDOW} seconds")
    if role not in domain.all_roles or role in (OPERATOR, INTAKE):
        raise _refuse("identity_invalid", f"{role!r} is not a role that acts through tools")
    _first_use(layout, session, call)
    return Identity(role, session)


def _first_use(layout: Layout, session: str, call: str) -> None:
    seen = _key_dir(layout) / f"{session}.seen"
    fd = os.open(seen, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        if call in handle.read().split():
            raise _refuse("identity_replayed", f"call {call} has already been used")
        handle.seek(0, os.SEEK_END)
        handle.write(call + "\n")


def identify(  # noqa: PLR0913 - one call's context
    domain: Domain,
    layout: Layout,
    tool: str | Sequence[str],
    args: Mapping[str, Any],
    *,
    writes: bool,
    now: datetime | None = None,
) -> Identity | None:
    """What a team's MCP server calls first in every tool.

    A write needs a valid signed identity: otherwise it is refused, and the
    attempt recorded as ``identity_rejected``. A read-only tool runs with the
    verified identity, or with none.
    """
    try:
        return verify_call(domain, layout, tool, args, now)
    except ForgeError as err:
        if not writes:
            return None
        claimed = args.get(FIELD)
        role = claimed.get("role") if isinstance(claimed, Mapping) else None
        EventStore(layout, domain).append(
            "identity_rejected",
            actor=ORCHESTRATOR,
            session="mcp",
            data={
                "tool": (tool if isinstance(tool, str) else tool[0])[:200],
                "reason": err.reason,
                "claimed_role": role if isinstance(role, str) else None,
            },
        )
        raise


def strip(args: Mapping[str, Any]) -> dict[str, Any]:
    """The arguments a tool works with: everything but the identity field."""
    return {k: v for k, v in args.items() if k != FIELD}


def mcp_hook(domain: Domain, hook_input: Mapping[str, Any]) -> HookDecision:
    """The identity hook's answer for a call to one of this team's MCP tools."""
    from .identity import pin_role  # noqa: PLC0415 - identity imports this module lazily
    from .paths import find_root  # noqa: PLC0415 - kept beside its one use

    tool = str(hook_input.get("tool_name"))
    tool_input = hook_input.get("tool_input")
    clean = strip(tool_input) if isinstance(tool_input, Mapping) else {}
    session = hook_input.get("session_id")
    if not (isinstance(session, str) and _SESSION.match(session)):
        return HookDecision("deny", "The identity hook could not read a valid session ID.")
    role = pin_role(domain, hook_input)
    if role is None:
        return HookDecision("allow", f"{tool} runs with no role (read-only)", clean)
    cwd = hook_input.get("cwd")
    try:
        layout = find_root(domain, start=Path(cwd) if isinstance(cwd, str) and cwd else None)
    except ForgeError:
        return HookDecision("deny", f"{tool} must run inside a {domain.title} project.")
    call = hook_input.get("tool_use_id")
    if not (isinstance(call, str) and call):
        call = "call_" + secrets.token_hex(12)
    signed = sign_call(layout, role, session, tool, clean, call)
    return HookDecision("allow", f"{tool} runs as {role}", signed)
