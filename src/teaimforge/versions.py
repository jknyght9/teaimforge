# SPDX-License-Identifier: Apache-2.0
"""Current schema versions of the records the core writes.

A reader of version N accepts any record of version N or lower: older records
are upgraded on read by the domain's migrations (``migrate.py``), and
``<forge> migrate`` rewrites them on disk.
"""

from __future__ import annotations

EVENT_SCHEMA_VERSION = 1
FRONT_MATTER_SCHEMA_VERSION = 1
CONFIG_SCHEMA_VERSION = 1

#: Record kind → (the key holding its version, the current version).
VERSIONED: dict[str, tuple[str, int]] = {
    "events": ("v", EVENT_SCHEMA_VERSION),
    "front_matter": ("schema", FRONT_MATTER_SCHEMA_VERSION),
    "config": ("schema", CONFIG_SCHEMA_VERSION),
}
