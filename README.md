# pluginforge (internal)

The shared core of the -forge Claude Code plugins: the hash-chained event log,
strict configuration, the CLI engine, pinned identity, lanes and walls, gates,
messaging and the learning loop. Domain plugins (Codersforge first) supply
their own item types, roles, workflows, gates and checks.

Not published. Each domain plugin carries a vendored, tested copy:

```bash
python scripts/vendor.py ../codersforge codersforge
```

See [docs/CORE.md](docs/CORE.md).

Checks: `ruff check . && ruff format --check . && mypy && pytest`
