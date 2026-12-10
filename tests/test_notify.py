# SPDX-License-Identifier: Apache-2.0
"""Notifications: the Claude UI hook, Slack, quiet hours and triggers."""

from __future__ import annotations

import io
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from teaimforge import notify
from teaimforge.cli import App
from teaimforge.config import load_config
from teaimforge.domain import Domain
from teaimforge.errors import ForgeError
from teaimforge.escalations import Escalations
from teaimforge.events import EventStore
from teaimforge.gates import Gates
from teaimforge.identity import Identity
from teaimforge.mcp_identity import FIELD, identify
from teaimforge.paths import Layout

ORCH = Identity("orchestrator", "s0")
OP = Identity("operator", "console")
HOOK = "https://hooks.slack.example/T0/B0/x"


def configure(layout: Layout, domain: Domain, extra: str = "") -> dict[str, Any]:
    if extra:
        text = layout.config.read_text(encoding="utf-8")
        layout.config.write_text(text + extra, encoding="utf-8")
    return dict(load_config(layout, domain).data)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Capture Slack posts instead of making them."""
    posts: list[str] = []
    monkeypatch.setattr(notify, "post", lambda _url, text: posts.append(text))
    return posts


@pytest.fixture
def slack(layout: Layout, domain: Domain, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setenv("TEAM_SLACK", HOOK)
    return configure(layout, domain, "notify:\n  slack:\n    webhook_env: TEAM_SLACK\n")


def kinds(layout: Layout, domain: Domain) -> list[str]:
    config = configure(layout, domain)
    return [
        n.kind for n in notify.pending(domain, config, EventStore(layout, domain).events(), "x")
    ]


# ------------------------------------------------------------------ what is sent


def test_gates_and_escalations_are_sent_by_default(layout: Layout, domain: Domain) -> None:
    Gates(layout, domain, ORCH).open("BUDGET", None, "Look at this")
    Escalations(layout, domain, ORCH).raise_("stuck", "the build will not start")
    assert kinds(layout, domain) == ["gate_opened", "escalation"]


def test_notify_on_chooses_what_is_sent(layout: Layout, domain: Domain) -> None:
    configure(layout, domain, "notify:\n  about: [escalation]\n")
    Gates(layout, domain, ORCH).open("BUDGET", None, "Look at this")
    Escalations(layout, domain, ORCH).raise_("stuck", "the build will not start")
    assert kinds(layout, domain) == ["escalation"]


def test_a_refused_identity_is_urgent(layout: Layout, domain: Domain) -> None:
    configure(layout, domain, "notify:\n  about: [identity_rejected]\n")
    with pytest.raises(ForgeError):
        identify(domain, layout, "mcp__t__x", {FIELD: {"role": "developer"}}, writes=True)
    config = configure(layout, domain)
    [note] = notify.pending(domain, config, EventStore(layout, domain).events(), "x")
    assert note.urgent and "developer" in note.text


def test_runs_and_budgets_have_their_own_notes(layout: Layout, domain: Domain) -> None:
    store = EventStore(layout, domain)
    store.append("run", actor="operator", session="c", data={"action": "end", "run_id": "r1",
                 "outcome": "done", "note": "all green"})  # fmt: skip
    store.append("budget", actor="operator", session="c", data={"action": "stopped",
                 "run_id": "r1", "kind": "minutes", "used": 61, "limit": 60})  # fmt: skip
    store.append("budget", actor="operator", session="c", data={"action": "warned"})
    configure(layout, domain, "notify:\n  about: [run_ended, budget_stopped]\n")
    notes = notify.pending(domain, configure(layout, domain), store.events(), "x")
    assert [n.kind for n in notes] == ["run_ended", "budget_stopped"]
    assert "all green" in notes[0].text and notes[1].urgent


# ------------------------------------------------------------------ the Claude UI


def test_the_claude_ui_shows_each_note_once(layout: Layout, domain: Domain) -> None:
    config = configure(layout, domain)
    assert notify.for_claude_ui(domain, layout, config) is None
    Gates(layout, domain, ORCH).open("BUDGET", None, "Look at this")
    text = notify.for_claude_ui(domain, layout, config)
    assert text is not None and "BUDGET:1" in text and "gate rule" in text
    assert notify.for_claude_ui(domain, layout, config) is None


def test_a_long_list_is_cut_short(layout: Layout, domain: Domain) -> None:
    for n in range(notify.MAX_LINES + 3):
        Escalations(layout, domain, ORCH).raise_(f"s{n}", f"blocked {n}")
    text = notify.for_claude_ui(domain, layout, configure(layout, domain))
    assert text is not None and "…and 3 more" in text and "18 waiting" in text


# ------------------------------------------------------------------ Slack


def test_slack_is_off_until_configured(layout: Layout, domain: Domain, sent: list[str]) -> None:
    Gates(layout, domain, ORCH).open("BUDGET", None, "Look at this")
    assert notify.flush(domain, layout, configure(layout, domain))["configured"] is False
    assert sent == []


def test_slack_gets_each_note_once(
    layout: Layout, domain: Domain, slack: dict[str, Any], sent: list[str]
) -> None:
    Gates(layout, domain, ORCH).open("BUDGET", None, "Look at this")
    assert notify.flush(domain, layout, slack)["sent"] == 1
    assert notify.flush(domain, layout, slack)["sent"] == 0
    assert len(sent) == 1 and "BUDGET:1" in sent[0]
    # The UI keeps its own account: Slack having it does not mark it shown.
    assert notify.for_claude_ui(domain, layout, slack) is not None


def test_a_failed_send_is_retried(
    layout: Layout, domain: Domain, slack: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(_url: str, _text: str) -> None:
        raise OSError("timed out")

    Gates(layout, domain, ORCH).open("BUDGET", None, "Look at this")
    monkeypatch.setattr(notify, "post", down)
    assert notify.flush(domain, layout, slack)["error"] == "timed out"
    posts: list[str] = []
    monkeypatch.setattr(notify, "post", lambda _u, t: posts.append(t))
    assert notify.flush(domain, layout, slack)["sent"] == 1


def test_quiet_hours_hold_all_but_urgent(
    layout: Layout, domain: Domain, slack: dict[str, Any], sent: list[str]
) -> None:
    config = configure(
        layout, domain, "  quiet_hours: 22:00-07:00\n  about: [escalation, identity_rejected]\n"
    )
    Escalations(layout, domain, ORCH).raise_("stuck", "blocked")
    with pytest.raises(ForgeError):
        identify(domain, layout, "mcp__t__x", {}, writes=True)
    night = datetime(2026, 12, 10, 23, 30).astimezone()
    day = datetime(2026, 12, 10, 9, 0).astimezone()
    assert notify.flush(domain, layout, config, night) == {
        "sent": 1, "held": 1, "error": None, "configured": True,
    }  # fmt: skip
    assert notify.flush(domain, layout, config, day)["sent"] == 1
    assert "refused" in sent[0] and "blocked" in sent[1]


def test_quiet_hours_within_one_day() -> None:
    config = {"notify": {"quiet_hours": "12:00-13:00"}}
    assert notify.quiet(config, datetime(2026, 1, 1, 12, 30))
    assert not notify.quiet(config, datetime(2026, 1, 1, 13, 0))
    assert not notify.quiet({"notify": {}})
    with pytest.raises(ForgeError, match="HH:MM"):
        notify.quiet({"notify": {"quiet_hours": "late"}})


def test_the_webhook_must_be_https(
    layout: Layout, domain: Domain, slack: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEAM_SLACK", "http://hooks.slack.example/x")
    with pytest.raises(ForgeError, match="https"):
        notify.webhook_url(domain, slack)
    monkeypatch.delenv("TEAM_SLACK")
    assert notify.webhook_url(domain, slack) is None


def test_send_test(
    layout: Layout, domain: Domain, slack: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    posts: list[str] = []
    monkeypatch.setattr(notify, "post", lambda _u, t: posts.append(t))
    notify.send_test(domain, slack)
    assert posts and "working" in posts[0]

    def down(_url: str, _text: str) -> None:
        raise OSError("404")

    monkeypatch.setattr(notify, "post", down)
    with pytest.raises(ForgeError, match="404"):
        notify.send_test(domain, slack)
    with pytest.raises(ForgeError, match="webhook_env"):
        notify.send_test(domain, {"notify": {}})


def test_post_sends_json(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    class Response:
        status = 200

        def __enter__(self) -> Response:
            return self

        def __exit__(self, *_: object) -> None:
            return None

    def fake(request: Any, timeout: int) -> Response:
        seen.update(body=json.loads(request.data), timeout=timeout)
        return Response()

    monkeypatch.setattr("urllib.request.urlopen", fake)
    notify.post(HOOK, "hello")
    assert seen == {"body": {"text": "hello"}, "timeout": notify.TIMEOUT}


# ------------------------------------------------------------------ command line


def _cli(app: App, capsys: pytest.CaptureFixture[str], stdin: str, *argv: str) -> tuple[int, str]:
    old = sys.stdin
    sys.stdin = io.StringIO(stdin)
    try:
        code = app.main(list(argv))
    finally:
        sys.stdin = old
    return code, capsys.readouterr().out


def test_the_notify_hook(
    tmp_path: Path,
    domain: Domain,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app = App(domain, version="1", description="t")
    assert app.main(["--quiet", "init", "--root", str(tmp_path), "--project", "p"]) == 0
    capsys.readouterr()
    hook = json.dumps({"cwd": str(tmp_path), "session_id": "abc"})
    assert _cli(app, capsys, hook, "hook", "notify") == (0, "")
    layout = Layout.at(tmp_path, domain)
    Gates(layout, domain, ORCH).open("BUDGET", None, "Look at this")
    code, out = _cli(app, capsys, hook, "hook", "notify")
    assert code == 0 and "BUDGET:1" in json.loads(out)["systemMessage"]
    assert _cli(app, capsys, hook, "hook", "notify") == (0, "")
    # Outside a project, or on bad input, it stays silent.
    assert _cli(app, capsys, json.dumps({"cwd": "/"}), "hook", "notify") == (0, "")
    monkeypatch.chdir(tmp_path)
    assert _cli(app, capsys, "not json", "hook", "notify") == (0, "")
    configure(layout, domain, "notify:\n  quiet_hours: soon\n")
    assert _cli(app, capsys, hook, "hook", "notify") == (0, "")


def test_the_session_end_hook(
    tmp_path: Path, domain: Domain, capsys: pytest.CaptureFixture[str]
) -> None:
    app = App(domain, version="1", description="t")
    assert app.main(["--quiet", "init", "--root", str(tmp_path), "--project", "p"]) == 0
    keys = Layout.at(tmp_path, domain).state / ".identity"
    keys.mkdir(exist_ok=True)
    (keys / "abc.key").write_bytes(b"k")
    hook = json.dumps({"cwd": str(tmp_path), "session_id": "abc"})
    assert _cli(app, capsys, hook, "hook", "session-end") == (0, "")
    assert not (keys / "abc.key").exists()
    assert _cli(app, capsys, "{}", "hook", "session-end") == (0, "")


def test_writing_commands_send_and_notify_commands(
    tmp_path: Path,
    domain: Domain,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app = App(domain, version="1", description="t")
    assert app.main(["--quiet", "init", "--root", str(tmp_path), "--project", "p"]) == 0
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TESTFORGE_SESSION", raising=False)
    monkeypatch.setenv("TESTFORGE_ROLE", "orchestrator")
    layout = Layout.at(tmp_path, domain)
    capsys.readouterr()
    assert app.main(["notify", "send"]) == 0
    assert "not set up" in capsys.readouterr().out

    configure(layout, domain, "notify:\n  slack:\n    webhook_env: TEAM_SLACK\n")
    monkeypatch.setenv("TEAM_SLACK", HOOK)

    def down(_url: str, _text: str) -> None:
        raise OSError("refused")

    monkeypatch.setattr(notify, "post", down)
    assert app.main(["--quiet", "gate", "open", "BUDGET", "--summary", "look"]) == 0
    assert "Slack not reached" in capsys.readouterr().err
    assert app.main(["notify", "send"]) != 0
    assert app.main(["notify", "test"]) != 0
    posts: list[str] = []
    monkeypatch.setattr(notify, "post", lambda _u, t: posts.append(t))
    capsys.readouterr()
    assert app.main(["notify", "send"]) == 0
    assert "Sent 1" in capsys.readouterr().out
    assert app.main(["notify", "test"]) == 0
    assert len(posts) == 2 and "BUDGET:1" in posts[0]
