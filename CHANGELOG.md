# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). Until 1.0, a minor version may
change the API; team plugins should pin one (`teaimforge>=0.19,<0.20`).

## [Unreleased]

## [0.19.0] - 2026-12-02

First public release. Earlier versions were carried inside each team plugin as
a vendored copy; team plugins now depend on this package instead.

### Included

- Event log: append-only, hash-chained, locked and fsynced, with `verify`,
  upgrade on read and `migrate` for schema changes.
- Strict, team-extensible configuration and project discovery.
- A command-line engine teams extend with their own commands and options.
- Pinned role identity and a lane-guard hook; walls that limit reads and writes
  by role, by item state and by the content an item points at.
- Items with parents, workflows with named checks (including `children_in`),
  gates with per-kind rulings, findings, insights and relayed messages.
- A SQLite index, a generated ledger, archives that keep non-text files beside
  the rollup, and age-encrypted backups with verified restores.
