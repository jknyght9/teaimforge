# teaimforge

The core for AI team plugins for Claude Code. A team does one kind of work,
with roles that each stay in their lane. teaimforge gives every team the same
foundation:

- an append-only, hash-chained event log of every change, decision and message,
  with locking, verification and schema migrations;
- items that move through workflows the team defines, with gates the operator
  rules on, findings, insights and messages between roles;
- pinned role identity and walls that limit what each role may read and write,
  enforced by Claude Code hooks;
- a command-line engine, a generated ledger, archives of closed items, and
  age-encrypted backups with verified restores.

A team plugin supplies everything specific to its field: item types, roles,
workflows, gates, checks and walls. [Codersforge](https://github.com/jknyght9/codersforge),
a software product team, is the first.

Status: pre-alpha. The API changes between minor versions until 1.0, so a team
should pin a minor version (`teaimforge>=0.19,<0.20`).

```bash
pip install teaimforge
```

The design is in [docs/CORE.md](docs/CORE.md).

## Development

```bash
python -m pip install -e '.[dev]'
ruff check . && ruff format --check . && mypy && pytest
```

The backup tests need [age](https://age-encryption.org).

## License

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
