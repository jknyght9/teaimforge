# Pluginforge — Core Design

| | |
|---|---|
| Status | Draft v0.1 — internal |
| Date | 2026-11-18 |
| Maintainer | Jacob Stauffer |
| First domain | Codersforge (software development) |

Pluginforge is the internal core shared by every "-forge" Claude Code plugin.
It runs a gated, multi-role team over an event-sourced record. A **domain
plugin** (Codersforge for software, a curriculum plugin for course development,
and so on) supplies everything specific to its field: item types, roles,
workflows, gates, checks, auditor standard and publishing targets.

The short version: **the core runs workflows; a domain defines them.**

---

## 1. What the core keeps, and what a domain supplies

| Area | Core (Pluginforge) | Domain plugin |
|---|---|---|
| Principles | All of §2 | — |
| State | Hash-chained event log, the CLI engine, config loading, index, ledger, archive, private state, backups, migrations | Item types and ID prefixes; its own event types beyond the core set |
| Workflows | State-machine engine that loads workflow definitions | The workflow definitions |
| Roles and lanes | Role registry, pinned identity, lane and wall enforcement, context manifests, allowed-pairs mechanism | The roles, their lanes, walls and manifests; which pairs may talk |
| Gates | Gate engine (rulings, desk-only, channels, expiry); universal gates CHARTER, ESC, MCP, PACK, RISK | Domain gates (e.g. spec approval, final evaluation, dependency, container, run) |
| Autonomy, loops, limits | Engine and settings | Default limits |
| Coordination | Orchestrator relay, message states, wake-ups | — |
| Learning loop | Lessons, promotion to rules, metrics | Example rules |
| Charter | Charter structure and change control (PRODUCT, RULES, CONVENTIONS, DESIGN, GLOSSARY, templates) | Interview questions and starter content |
| Tool and MCP layer | Per-role scoping, MCP gate, packs mechanism | Its catalog of servers and packs |
| Independent auditor | The pattern: scheduled sweeps, findings with deadlines, RISK acceptance | The standard it audits against |
| Checks | Runner and result events | The checks |
| Publishing | Adapter interface, sanitization filter, notifications, TUI | Its adapters |
| Validation | Role-evaluation framework, scenario harness | Its sample project and eval cases |

### Examples of the split

| | Codersforge | A curriculum plugin |
|---|---|---|
| Item types | Epic, Feature, Bug, Chore, Refactor, Spike, Security finding | Course, Module, Lesson, Assessment, Revision |
| Roles | Product Analyst, Architect, Test Engineer, Developer, Verifier, Data Analyst, Tech Writer, Presenter, Security Auditor | e.g. Curriculum Lead, Instructional Designer, Subject Expert, Assessment Writer, Accessibility Reviewer, Editor |
| "Nothing grades its own work" | Tests written blind; Verifier independent of Developer | Assessments written blind to lesson drafts; review independent of the author |
| Auditor standard | NIST SSDF, CIS Docker Benchmark | e.g. accessibility (WCAG), copyright and licensing, student-data privacy |
| Checks | Tests, linters, type checks, scanners | e.g. learning-objective coverage, reading level, alt text and captions, citation checks |
| Publishing | GitHub / Forgejo | e.g. LMS export |

---

## 2. Core principles

1. **Files are the record; events are the signal.** Roles read inputs from disk
   and write outputs to disk; hand-offs are driven by events, never by someone
   noticing a changed file.
2. **State changes go through one door:** the domain's CLI, built on the core.
   Generated views are never hand-edited.
3. **One relay.** The operator talks to the orchestrator; the orchestrator talks
   to the roles. Every message is logged.
4. **Identity is pinned, not claimed.** It comes from Claude Code's `agent_type`
   in hook input, never from an argument.
5. **Lanes and walls are enforced in code**, not described in prompts.
6. **Nothing grades its own work.**
7. **Least privilege, approved by the operator.** Anything that grants access or
   changes the rules passes a gate.
8. **Every loop is bounded.**
9. **The operator decides at gates; everything between runs unattended.**
10. **Surface what matters; name things in full** (`ID — title — path`).
11. **Instructions are soft, checks are hard.**
12. **The core is domain-neutral.** It knows no item type, role or standard of
    its own beyond the universal gates.
13. **Private by default.** A domain's state folder is never committed to the
    product repository; it is its own encrypted-remote git repository.

---

## 3. The domain definition

A domain plugin ships one definition the core loads at start-up.

```python
DOMAIN = Domain(
    name="codersforge",  # CLI name, package name
    title="Codersforge",
    state_dir=".codersforge",  # under the project root
    env_prefix="CODERSFORGE",  # CODERSFORGE_ROLE, CODERSFORGE_DEBUG, ...
    event_types=(...),  # added to the core event types
    config_schema={...},  # added to the core config keys
    roles=("developer", ...),  # added to the core roles
    # later features add: item types, workflows, gates, checks
)
```

Everything a domain adds is **additive**: it may add keys, types and rules, but
may not loosen a core rule (for example, it cannot remove the operator-only rule
for gate rulings, or allow a role to set its own identity).

### Roles and identity

The core has two roles of its own: `orchestrator` (the main Claude Code
session) and `operator` (the human). A domain adds its team roles. Identity is
pinned, never claimed:

| Source | Rule |
|---|---|
| Hook input `agent_type` | Absent → `orchestrator`. A domain role, bare (`developer`) or under the plugin (`codersforge:developer`) → that role. Anything else (`Explore`, another plugin's agents) → no role: it may read but not write. Never `operator`. |
| `<PREFIX>_ROLE` | The only identity the CLI reads. Commands that write events refuse without it (exit 2, `missing_identity`). |
| `<PREFIX>_SESSION` | The session ID; `console` when a role is set by hand in a terminal. |

The `identity` PreToolUse hook (`pluginforge.identity.identity_hook`) joins the
two. For a Bash call that is only a CLI call, it re-runs the command under
`env -u <PREFIX>_ROLE -u <PREFIX>_SESSION <PREFIX>_ROLE=<pinned> <PREFIX>_SESSION=<id>`,
rebuilt from the parsed words, and allows it. It denies a CLI call inside a
pipeline, chain, redirect, subshell, expansion or multi-line command, and any
Bash call that mentions either variable. Other calls pass with no opinion, so
normal permissions apply. On input it cannot read, it denies.

Limit: the hook sees command text, not the processes it starts, so a script
that calls the CLI indirectly inherits the session's environment. The signed
identity on MCP calls is the authoritative channel; lane rules must stop roles
writing agent definitions.

### Config

`<state_dir>/config.yaml` has a core part and a domain part, validated together.
Unknown keys anywhere are rejected (exit 5), so a typo is never silently ignored.

| Core keys | Meaning |
|---|---|
| `schema` | Config schema version (1) |
| `project` | Project name |
| `autonomy` | `supervised` \| `gated` \| `unattended` |
| `limits` | Loop and budget limits |
| `models` | Model per role |
| `messaging` | Pairs removed from the domain's matrix; urgent escalation time |
| `notify` | Notification adapters and desk-only gates |
| `forge` | Publishing adapter settings |

Codersforge adds `packs`, `checks`, `coverage_min_changed_lines`, `mcp`,
`security` and `quality`.

### Events

Core event types: `created`, `renamed`, `state`, `assigned`, `gate_opened`,
`gate_ruled`, `finding`, `finding_resolved`, `lesson`, `msg`, `msg_state`,
`check_run`, `sync`, `budget`, `wall_violation`, `agent_start`, `agent_stop`,
`tool_use`. A domain adds its own (Codersforge adds `commit` and `pr`).
The envelope, hash chain and write rules are core and identical for every
domain.

---

## 4. How a domain gets the core: vendoring

Pluginforge is internal: it is not published as a package of its own. Each
domain plugin carries a **vendored copy** of the core inside its own package:

```
codersforge/src/codersforge/_core/      ← copied from pluginforge/src/pluginforge/
codersforge/src/codersforge/_core/CORE_VERSION   ← core version, source commit, file hashes
codersforge/tests/core/                  ← the core's tests, imports rewritten
```

- `scripts/vendor.py <domain-repo> <package>` copies the core and its tests,
  rewrites test imports, and writes `CORE_VERSION`.
- The core uses only relative imports internally, so the copy works unchanged.
- The domain's CI runs the core's tests against the vendored copy, so a domain
  cannot ship a core it has not tested.
- A domain never edits `_core/`. Changes go to Pluginforge first, then are
  re-vendored. A test in the domain checks `_core/` against `CORE_VERSION`
  hashes.

**What "internal" means here.** A public domain plugin is published under its
own license, and its vendored core is visible in it like the rest of its code.
Pluginforge stays internal as a product and a repository — its roadmap,
decisions and unreleased work — not as hidden code.

---

## 5. Core build plan

| Feature | State |
|---|---|
| Errors, exit codes, output (JSON and terse human) | Done |
| Domain definition (`Domain`) | Done — name, state dir, env prefix, event types, config schema |
| Config: strict, domain-extensible loading; root discovery; `init` | Done (FEAT-0013) |
| Event store: locked, fsynced, hash-chained append; ULIDs; envelope validation; `verify`; streaming reader | Done (FEAT-0002) |
| CLI engine (command registry supplied by the domain) | Next — before items and state machines |
| Role identity: core roles, pinning, `identity` hook | Done (FEAT-0003) |
| Walls; signed identity for MCP calls | Next — with the MCP server |
| Items, IDs and the workflow engine (definitions from the domain) | Next — replaces fixed tables in the Codersforge contract |
| Gates engine and universal gates | Next |
| Messages, index, ledger, archive, migrations, private state | Then |

---

## 6. Open questions

1. **Workflow definition format:** Python data in the domain package (typed,
   testable) or a YAML file (editable without code). Proposed: Python data,
   exported to YAML for documentation.
2. **One project, two domains:** can a repository use two domain plugins at
   once (for example, a course that ships software)? Proposed: yes — each has
   its own state folder and CLI; they do not share events.
