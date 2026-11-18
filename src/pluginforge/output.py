# SPDX-License-Identifier: Apache-2.0
"""Terse human output or a single JSON document, never both (core contract)."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from typing import Any, TextIO

from .errors import ForgeError


@dataclass
class Output:
    """Where and how a command reports its result."""

    prog: str = "pluginforge"
    json_mode: bool = False
    quiet: bool = False
    stdout: TextIO = field(default_factory=lambda: sys.stdout)
    stderr: TextIO = field(default_factory=lambda: sys.stderr)

    def result(self, document: dict[str, Any], human: str) -> None:
        """Report success: the JSON document with ``--json``, else one terse line."""
        if self.json_mode:
            self._write_json(self.stdout, document)
        elif not self.quiet:
            print(human, file=self.stdout)

    def error(self, err: ForgeError) -> None:
        """Report a failure. Errors are shown even with ``--quiet``."""
        if self.json_mode:
            self._write_json(self.stdout, err.envelope())
        else:
            print(f"{self.prog}: {err.detail} [{err.reason}]", file=self.stderr)

    @staticmethod
    def _write_json(stream: TextIO, document: dict[str, Any]) -> None:
        stream.write(json.dumps(document, sort_keys=True, ensure_ascii=False))
        stream.write("\n")
