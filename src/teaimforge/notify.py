# SPDX-License-Identifier: Apache-2.0
"""Notifications: telling the operator what is waiting on them.

What is sent is chosen by ``notify.about`` (default: gates opened and escalations;
also ``budget_stopped``, ``identity_rejected``, ``secret_rejected`` and ``run_ended``). Each
notification names the item, says what is needed and how to act; it never
carries more of the record than that.

Channels:

- **The Claude UI**, always on. The ``hook notify`` entry point, run on
  SessionStart and UserPromptSubmit, shows what is new since the UI last showed
  anything, once.
- **Slack**, when ``notify.slack.webhook_env`` names an environment variable
  holding an incoming-webhook URL. The URL is a secret: it never goes in
  ``config.yaml``. Sending happens after the command that caused it, outside the
  log's lock, with a short timeout; a failure is retried by the next command.
  During ``notify.quiet_hours`` (``HH:MM-HH:MM``, local time) only urgent
  notifications go out: desk-only gates, refused identities and stopped budgets.

Each delivery is a ``notified`` event listing the events it covered, so nothing
is sent twice. Notifications only inform: a gate is ruled at the desk
or in Claude, never by replying in Slack.
"""

from __future__ import annotations

import json
import os
import re
import urllib.request
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, time
from typing import Any

from .domain import ORCHESTRATOR, Domain
from .errors import ExitCode, ForgeError
from .events import EventStore
from .paths import Layout

UI = "claude-ui"
SLACK = "slack"
MAX_LINES = 15
TIMEOUT = 5
_QUIET = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$")


@dataclass(frozen=True)
class Note:
    """One thing to tell the operator."""

    event: str  # the event it comes from
    kind: str  # one of config.NOTIFY_ABOUT
    text: str
    urgent: bool = False


def _note(domain: Domain, event: Mapping[str, Any]) -> Note | None:
    kind = event.get("type")
    data = event.get("data") or {}
    item = event.get("item")
    title = event.get("title")
    on = f"{item} — {title}" if item else "the project"
    cmd = domain.name
    if kind == "gate_opened":
        gate = data.get("gate", "")
        desk = " (at your desk)" if data.get("desk_only") else ""
        return Note(
            event["id"],
            "gate_opened",
            f"Gate {gate} on {on} needs your ruling{desk}: {data.get('summary', '')}. "
            f"`{cmd} gate rule {gate} <ruling>`",
            urgent=bool(data.get("desk_only")),
        )
    if kind == "escalation" and data.get("action") == "opened":
        return Note(
            event["id"],
            "escalation",
            f"{data.get('esc_id')} on {on}: {data.get('reason', '')}. `{cmd} inbox`",
        )
    if kind == "budget" and data.get("action") == "stopped":
        return Note(
            event["id"],
            "budget_stopped",
            f"Work stopped: run {data.get('run_id')} passed its {data.get('kind')} budget "
            f"({data.get('used')} of {data.get('limit')}). `{cmd} run status`",
            urgent=True,
        )
    if kind == "identity_rejected":
        return Note(
            event["id"],
            "identity_rejected",
            f"A call to {data.get('tool')} was refused ({data.get('reason')}), claiming "
            f"{data.get('claimed_role') or 'no role'}. Something may be misconfigured or "
            "misbehaving.",
            urgent=True,
        )
    if kind == "secret_rejected":
        return Note(
            event["id"],
            "secret_rejected",
            f"{event.get('actor')} tried to put a secret ({data.get('kind')}) in a "
            f"{data.get('event_type')} on {on}; it was refused. If it was real, rotate it.",
            urgent=True,
        )
    if kind == "run" and data.get("action") == "end":
        return Note(
            event["id"],
            "run_ended",
            f"Run {data.get('run_id')} ended: {data.get('outcome')}"
            + (f" ({data['note']})" if data.get("note") else "")
            + ".",
        )
    return None


def pending(
    domain: Domain, config: Mapping[str, Any], events: Iterable[Mapping[str, Any]], channel: str
) -> list[Note]:
    """What ``channel`` has not delivered yet, as ``notify.about`` selects."""
    wanted = set((config.get("notify") or {}).get("about") or ())
    notes: list[Note] = []
    done: set[str] = set()
    for event in events:
        if event.get("type") == "notified" and event["data"].get("channel") == channel:
            done.update(event["data"].get("events") or ())
            continue
        note = _note(domain, event)
        if note is not None and note.kind in wanted:
            notes.append(note)
    return [n for n in notes if n.event not in done]


def quiet(config: Mapping[str, Any], now: datetime | None = None) -> bool:
    """Whether ``notify.quiet_hours`` holds now (local time)."""
    text = (config.get("notify") or {}).get("quiet_hours")
    if not text:
        return False
    match = _QUIET.match(text)
    if match is None:
        raise ForgeError(
            ExitCode.DATA, "config_invalid", "notify.quiet_hours is HH:MM-HH:MM, e.g. 22:00-07:00"
        )
    h1, m1, h2, m2 = (int(g) for g in match.groups())
    start, end = time(h1, m1), time(h2, m2)
    clock = (now or datetime.now().astimezone()).time()
    return start <= clock < end if start <= end else clock >= start or clock < end


def render(domain: Domain, notes: list[Note]) -> str:
    head = f"{domain.title}: {len(notes)} waiting on you" if len(notes) > 1 else domain.title
    lines = [f"• {n.text}" for n in notes[:MAX_LINES]]
    if len(notes) > MAX_LINES:
        lines.append(f"…and {len(notes) - MAX_LINES} more. `{domain.name} inbox`")
    return head + "\n" + "\n".join(lines)


def _mark(store: EventStore, channel: str, notes: list[Note]) -> None:
    store.append(
        "notified",
        actor=ORCHESTRATOR,
        session="notify",
        data={"channel": channel, "events": [n.event for n in notes]},
    )


def for_claude_ui(domain: Domain, layout: Layout, config: Mapping[str, Any]) -> str | None:
    """What the Claude UI has not shown yet, marked shown; ``None`` if nothing."""
    store = EventStore(layout, domain)
    notes = pending(domain, config, store.events(), UI)
    if not notes:
        return None
    _mark(store, UI, notes)
    return render(domain, notes)


def webhook_url(domain: Domain, config: Mapping[str, Any]) -> str | None:
    """The Slack webhook URL, if configured and set; refuses one that is not https."""
    name = ((config.get("notify") or {}).get("slack") or {}).get("webhook_env")
    if not name:
        return None
    url = os.environ.get(name)
    if not url:
        return None
    if not url.startswith("https://"):
        raise ForgeError(
            ExitCode.DATA, "webhook_insecure", f"${name} must be an https:// webhook URL"
        )
    return url


def post(url: str, text: str) -> None:
    """Send one Slack message. Raises OSError on any failure."""
    body = json.dumps({"text": text}).encode()
    request = urllib.request.Request(  # noqa: S310 - https only, checked by webhook_url
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:  # nosec B310  # noqa: S310
        if response.status >= 300:  # pragma: no cover - urlopen raises for most
            raise OSError(f"webhook answered {response.status}")


def flush(
    domain: Domain, layout: Layout, config: Mapping[str, Any], now: datetime | None = None
) -> dict[str, Any]:
    """Send what Slack has not delivered yet. Never raises for a failed send."""
    url = webhook_url(domain, config)
    if url is None:
        return {"sent": 0, "held": 0, "error": None, "configured": False}
    store = EventStore(layout, domain)
    notes = pending(domain, config, store.events(), SLACK)
    if quiet(config, now):
        held = [n for n in notes if not n.urgent]
        notes = [n for n in notes if n.urgent]
    else:
        held = []
    if not notes:
        return {"sent": 0, "held": len(held), "error": None, "configured": True}
    try:
        post(url, render(domain, notes))
    except OSError as err:
        return {"sent": 0, "held": len(held), "error": str(err)[:200], "configured": True}
    _mark(store, SLACK, notes)
    return {"sent": len(notes), "held": len(held), "error": None, "configured": True}


def send_test(domain: Domain, config: Mapping[str, Any]) -> None:
    url = webhook_url(domain, config)
    if url is None:
        raise ForgeError(
            ExitCode.USAGE,
            "notify_unconfigured",
            "set notify.slack.webhook_env in config.yaml, and that variable to the webhook URL",
        )
    try:
        post(url, f"{domain.title}: notifications are working.")
    except OSError as err:
        raise ForgeError(ExitCode.DATA, "notify_failed", f"Slack refused: {err}") from None
