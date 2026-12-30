# SPDX-License-Identifier: Apache-2.0
"""Secrets never enter the record.

Every event is checked before it is appended. A write that contains something
shaped like a credential (a private key, an access token, a webhook URL) is
refused, and the refusal is recorded as a ``secret_rejected`` event that names
the kind of secret and the event type, never the value.

The patterns are a fixed set with distinctive prefixes, so that ordinary prose
is not refused. They catch the common accident (a key pasted into a message),
not a determined attempt to hide one.
"""

from __future__ import annotations

import re

#: kind → pattern. Each has a prefix or shape that prose does not use.
PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")),
    ("age_secret_key", re.compile(r"AGE-SECRET-KEY-1[0-9A-Z]{58}")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,})")),
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("openai_key", re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{40,}")),
    ("slack_token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    ("slack_webhook", re.compile(r"hooks\.slack\.com/services/T[A-Za-z0-9]+/B[A-Za-z0-9]+/\w+")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("stripe_key", re.compile(r"\b[rs]k_live_[0-9A-Za-z]{24,}")),
    ("pypi_token", re.compile(r"\bpypi-AgE[A-Za-z0-9_-]{50,}")),
    ("npm_token", re.compile(r"\bnpm_[A-Za-z0-9]{36}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
)


def find_secret(text: str) -> str | None:
    """The kind of the first secret in ``text``, or ``None``."""
    for kind, pattern in PATTERNS:
        if pattern.search(text):
            return kind
    return None
