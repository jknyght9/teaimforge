# SPDX-License-Identifier: Apache-2.0
"""ULIDs: 48-bit millisecond timestamp + 80 random bits, Crockford base32.

Implemented here to avoid a dependency (EPIC-0001 open question 1).
"""

from __future__ import annotations

import re
import secrets
import time

ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
PATTERN = re.compile(r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$")
_MAX_TIME = (1 << 48) - 1


def new_ulid(now_ms: int | None = None, randomness: int | None = None) -> str:
    """A new 26-character ULID."""
    ms = int(time.time() * 1000) if now_ms is None else now_ms
    if not 0 <= ms <= _MAX_TIME:
        raise ValueError("timestamp out of range for a ULID")
    rand = secrets.randbits(80) if randomness is None else randomness
    if not 0 <= rand < (1 << 80):
        raise ValueError("randomness out of range for a ULID")
    value = (ms << 80) | rand
    chars = []
    for _ in range(26):
        chars.append(ALPHABET[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


def is_ulid(text: str) -> bool:
    """Whether ``text`` is a well-formed ULID."""
    return bool(PATTERN.match(text))
