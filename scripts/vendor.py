# SPDX-License-Identifier: Apache-2.0
"""Copy the Pluginforge core and its tests into a domain plugin (CORE.md §4).

    python scripts/vendor.py ../codersforge codersforge

Writes:
  <repo>/src/<package>/_core/          the core package, unchanged
  <repo>/src/<package>/_core/CORE_VERSION   version, source commit, file hashes
  <repo>/tests/core/                   the core tests, imports rewritten

Existing vendored files are replaced. Nothing else in the domain is touched.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
CORE = HERE / "src" / "pluginforge"
TESTS = HERE / "tests"


def core_version() -> str:
    match = re.search(r'__version__ = "([^"]+)"', (CORE / "__init__.py").read_text())
    if not match:
        raise SystemExit("cannot read pluginforge version")
    return match.group(1)


def source_commit() -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(HERE), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
        dirty = subprocess.run(
            ["git", "-C", str(HERE), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return result.stdout.strip() + ("-dirty" if dirty else "")


def copy_core(dest: Path) -> dict[str, str]:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    hashes: dict[str, str] = {}
    for source in sorted(CORE.iterdir()):
        if source.suffix not in {".py", ".typed"}:
            continue
        target = dest / source.name
        shutil.copyfile(source, target)
        hashes[source.name] = hashlib.sha256(target.read_bytes()).hexdigest()
    return hashes


def copy_tests(dest: Path, package: str) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    (dest / "__init__.py").write_text("")
    for source in sorted(TESTS.glob("*.py")):
        text = source.read_text()
        text = re.sub(r"\bfrom pluginforge\b", f"from {package}._core", text)
        text = re.sub(r"\bimport pluginforge\b", f"import {package}._core", text)
        # Dotted module paths in strings, e.g. monkeypatch.setattr("pluginforge.items.os…").
        text = re.sub(r"\bpluginforge\.(?=[a-z_])", f"{package}._core.", text)
        left = re.search(r"\bpluginforge\b[.\s]", text)
        if left:
            line = text[: left.start()].count("\n") + 1
            raise SystemExit(f"{source.name}:{line}: a pluginforge reference survived vendoring")
        header = (
            "# Vendored from pluginforge. Do not edit here; change pluginforge and re-vendor.\n"
        )
        (dest / source.name).write_text(header + text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("repo", type=Path, help="domain plugin repository")
    parser.add_argument("package", help="domain package name, e.g. codersforge")
    args = parser.parse_args(argv)

    package_dir = args.repo / "src" / args.package
    if not package_dir.is_dir():
        print(f"no package at {package_dir}", file=sys.stderr)
        return 1
    hashes = copy_core(package_dir / "_core")
    copy_tests(args.repo / "tests" / "core", args.package)
    manifest = {
        "core": "pluginforge",
        "version": core_version(),
        "source_commit": source_commit(),
        "files": hashes,
    }
    (package_dir / "_core" / "CORE_VERSION").write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"vendored pluginforge {manifest['version']} into {package_dir / '_core'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
