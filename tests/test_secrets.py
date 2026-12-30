# SPDX-License-Identifier: Apache-2.0
"""Secrets never enter the record: the log keeps everything forever, so a pasted
credential would outlive any rotation. A write holding one is refused and the
refusal recorded, without the value."""

from __future__ import annotations

import pytest

from teaimforge import notify
from teaimforge.domain import Domain
from teaimforge.errors import ExitCode, ForgeError
from teaimforge.events import EventStore
from teaimforge.secrets_check import PATTERNS, find_secret

# Built at run time so that no secret scanner flags this file.
SAMPLES = {
    "private_key": "-----BEGIN OPENSSH " + "PRIVATE KEY-----\nb3BlbnNzaA==",
    "age_secret_key": "AGE-SECRET-KEY-" + "1" + "Q" * 58,
    "aws_access_key": "AKIA" + "Z7" * 8,
    "github_token": "ghp" + "_" + "a1B2" * 9,
    "anthropic_key": "sk-ant-" + "api03-" + "x" * 30,
    "openai_key": "sk-" + "proj-" + "Ab3" * 15,
    "slack_token": "xox" + "b-" + "1234567890-abcdef",
    "slack_webhook": "https://hooks.slack" + ".com/services/T0001/B0002/" + "c" * 24,
    "google_api_key": "AI" + "za" + "S" * 35,
    "stripe_key": "sk" + "_live_" + "4" * 24,
    "pypi_token": "pypi-" + "AgE" + "N" * 60,
    "npm_token": "npm" + "_" + "k" * 36,
    "jwt": "eyJ" + "hbGciOiJI" + ".eyJ" + "zdWIiOiIx" + "." + "SflKxwRJ",
}

PROSE = [
    "Rotate the deploy key; it lives in the DEPLOY_KEY environment variable.",
    "See vault path secret/data/ci/pypi for the token.",
    "The private key is in ~/.ssh/id_ed25519, never in the record.",
    "ask-anthropic-about-this sk-short",
    "TASK-0001 — fix the AKIA prefix check",
]


def test_every_pattern_has_a_sample() -> None:
    assert {kind for kind, _ in PATTERNS} == set(SAMPLES)


@pytest.mark.parametrize(("kind", "sample"), sorted(SAMPLES.items()))
def test_each_kind_of_secret_is_found(kind: str, sample: str) -> None:
    assert find_secret(f"the value is {sample} ok") == kind


@pytest.mark.parametrize("text", PROSE)
def test_prose_about_secrets_is_not_refused(text: str) -> None:
    assert find_secret(text) is None


def test_a_write_with_a_secret_is_refused_and_recorded(store: EventStore) -> None:
    store.append("insight", actor="verifier", session="s1", data={"summary": "fine"})
    key = SAMPLES["aws_access_key"]
    with pytest.raises(ForgeError) as caught:
        store.append("insight", actor="verifier", session="s1", data={"summary": f"use {key}"})
    assert (caught.value.code, caught.value.reason) == (ExitCode.REFUSED, "secret_in_record")
    assert key not in caught.value.detail

    events = list(store.events())
    assert [e["type"] for e in events] == ["insight", "secret_rejected"]
    rejected = events[-1]
    assert rejected["actor"] == "verifier"
    assert rejected["data"] == {"kind": "aws_access_key", "event_type": "insight"}
    assert key not in store.layout.events.read_text(encoding="utf-8")
    assert store.verify().ok


def test_a_secret_in_a_title_does_not_reach_the_rejection(store: EventStore) -> None:
    token = SAMPLES["github_token"]
    with pytest.raises(ForgeError):
        store.append(
            "created", actor="operator", session="s1", item="FEAT-0001", title=f"add {token}"
        )
    rejected = list(store.events())[-1]
    assert rejected["type"] == "secret_rejected"
    assert "item" not in rejected
    assert "title" not in rejected
    assert token not in store.layout.events.read_text(encoding="utf-8")


def test_a_clean_title_names_the_item_in_the_rejection(store: EventStore) -> None:
    with pytest.raises(ForgeError):
        store.append(
            "insight",
            actor="verifier",
            session="s1",
            item="FEAT-0001",
            title="Deploy",
            data={"summary": SAMPLES["slack_webhook"]},
        )
    rejected = list(store.events())[-1]
    assert (rejected["item"], rejected["title"]) == ("FEAT-0001", "Deploy")


def test_the_operator_hears_of_a_rejected_secret(store: EventStore, domain: Domain) -> None:
    with pytest.raises(ForgeError):
        store.append("insight", actor="verifier", session="s1", data={"x": SAMPLES["jwt"]})
    config = {"notify": {"about": ["secret_rejected"]}}
    notes = notify.pending(domain, config, store.events(), notify.UI)
    assert len(notes) == 1
    assert notes[0].urgent
    assert "jwt" in notes[0].text
    assert "rotate" in notes[0].text
