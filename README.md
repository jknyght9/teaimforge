# teaimforge

**teaimforge** is the core for building teams of AI agents in Claude Code. Each
team does one kind of work, with roles that each have one job, can touch only
what that job needs, and stop at gates where a person decides.

Define a team's roles, work items, workflows, gates and walls in one Python
file, and teaimforge supplies everything else: a permanent, tamper-evident
event log, enforced identity and walls, autonomy levels, notifications, a
command line and an MCP server. Every team built on it works the same way.

**[How teaimforge works](docs/how-it-works.html)** (a plain-language explainer; open it in a browser) · **[Core design](docs/CORE.md)**

---

## Features

- **Event log:** every change, ruling and message is one entry in an append-only, hash-chained log that is locked, verified and migrated on upgrade
- **Secret check:** a write that holds a key, token or credential is refused, and only the kind of secret is recorded
- **Roles and identity:** a role's identity comes from Claude Code's hook input, never from what the agent claims; MCP writes need a signed identity
- **Walls:** each role reads and writes only the files its job needs, enforced by a hook on every tool call
- **Workflows and gates:** items move through the states a team defines; gates wait for a ruling (accept, revise, reject), and desk-only gates always wait for you
- **The charter:** every agent starts with the core's rules, then the team's own
- **Findings, insights and messages:** reviews are recorded as findings, lessons as insights, and every message between roles is relayed by the orchestrator and logged
- **Autonomy:** four levels (supervised, gated, delegated, unattended), with runs, budgets, escalations, standing approvals and signals from outside
- **Notifications:** gates and escalations show in Claude, and in Slack through an incoming webhook
- **Command line and MCP server:** one set of commands, offered both in the terminal and as typed MCP tools
- **Records you can keep:** a generated ledger, archives of closed items, and age-encrypted backups with verified restores
- **Team generator:** `teaimforge new-team` writes a complete team plugin whose tests pass as generated

---

## Requirements

- Python 3.11 or newer
- [Claude Code](https://claude.com/claude-code), to run a team
- [pipx](https://pipx.pypa.io), recommended for installing a team's command
- git, for the team's state folder (it is a repository of its own)
- [age](https://age-encryption.org), for encrypted backups and their tests

---

## Quick Start

### 1. Install the core

```bash
pip install 'teaimforge[mcp]'
```

### 2. Generate a team

```bash
teaimforge new-team acme --title "Acme Works"
cd acme
pip install -e '.[dev]'
pytest
```

This writes a working team to start from: two roles (worker and reviewer), one
item type, a workflow with a gate, a wall and a limit, with its command line,
MCP server, agents, hooks, CI and tests.

### 3. Make it your team

Rename the roles, item types and gates, and add your own rules:

| File | What it holds |
|------|---------------|
| `src/acme/domain.py` | Roles, item types, gates, walls, limits and the team's rules |
| `src/acme/workflows.yaml` | The states items move through, and what each move requires |
| `agents/` | One agent per role; its `model:` line picks the role's model |
| `hooks/hooks.json` | Identity, walls, the charter, notifications (generated; keep it) |

A definition that breaks a core rule fails the team's tests, not your session.

### 4. Load it into Claude Code

```bash
pipx install .                     # the acme command, for every project
claude --plugin-dir ~/code/acme    # load the plugin, from the project you work in
```

### 5. Use it in a project

```bash
cd ~/work/my-project
acme init                          # create the team's state folder
acme inbox                         # what is waiting on you
acme --help                        # every command; the same ones are MCP tools
```

The state folder (`.acme/`) is private: it is never committed to your project.

---

## How It Works

```mermaid
flowchart LR
    Op["Operator (you)"] -->|requests, rulings| Orch[Orchestrator]
    Orch -->|hands work to| W[Worker]
    Orch -->|hands work to| R[Reviewer]
    W -->|moves item| G{"Gate: REVIEW"}
    R -->|findings| G
    G -->|waits for your ruling| Op
    W & R & Orch & Op -->|every step| Log[("Event log")]
```

You talk to the orchestrator, and the orchestrator talks to the roles. Each
role works behind its walls until the work reaches a gate, where it waits for
your ruling. Every step, refusals included, is written to the event log.

---

## Examples

| Example | Description |
|---------|-------------|
| [`examples/pressroom/`](examples/pressroom) | Press Room: a researcher, a writer and an editor. Walls between sources and posts, message rules, a desk-only publish gate and a team rule, each checked by its own tests |
| `teaimforge new-team NAME` | The generated starting point: a worker and a reviewer with one gate |

---

## Choosing Models

Each role's model is set in its agent file, `agents/<role>.md`, with
`model:` (`inherit`, `sonnet`, `opus`, `haiku`, or a full model ID).
`inherit` runs the role on the main session's model, which you choose in
Claude Code (`/model`, `--model`, or `model` in `settings.json`).

---

## Testing

```bash
python -m pip install -e '.[dev]'
ruff check . && ruff format --check . && mypy && pytest
bandit -q -c pyproject.toml -r src
```

The suite runs 695 tests at about 99 % branch coverage (the minimum is 90 %).
It includes a test that generates a team with `new-team` and runs that team's
own tests, and one that builds the Press Room example against the core. The
backup and restore tests need `age` on your `PATH`.

To test the example team on its own:

```bash
cd examples/pressroom
pip install -e '.[dev]'
pytest
```

---

## Project Structure

```
.
├── src/teaimforge/
│   ├── domain.py          # The Domain a team supplies, and its validation
│   ├── events.py          # The event log, and the secret check on every write
│   ├── items.py           # Items and IDs
│   ├── workflow.py        # The workflow engine and built-in checks
│   ├── gates.py           # Gates and rulings
│   ├── identity.py        # Pinned identity and the identity hook
│   ├── mcp_identity.py    # Signed identity for MCP tools
│   ├── walls.py           # Walls and the lane-guard hook
│   ├── charter.py         # The rules every agent is given
│   ├── autonomy.py        # Autonomy levels and go-aheads
│   ├── runs.py            # Runs and budgets
│   ├── notify.py          # Notifications in Claude and Slack
│   ├── cli.py             # The command line every team shares
│   ├── mcp_server.py      # The MCP server
│   ├── scaffold.py        # teaimforge new-team
│   └── templates/team/    # The team plugin new-team writes
├── examples/pressroom/    # A complete example team
├── tests/                 # The core's tests
└── docs/
    ├── CORE.md            # The core's design and contract
    └── how-it-works.html  # A plain-language explainer
```

---

## Status

Pre-alpha. The API can change between minor versions until 1.0, so a team
pins one minor version:

```toml
dependencies = ["teaimforge[mcp]>=0.23,<0.24"]
```

Changes are listed in [CHANGELOG.md](CHANGELOG.md). To report a vulnerability,
see [SECURITY.md](SECURITY.md); please don't open a public issue.

---

## License

This project is open source and distributed under the Apache License 2.0. See
[LICENSE](LICENSE) and [NOTICE](NOTICE).

> This software is provided on an "AS IS" basis, without warranties or conditions of any kind, either express or implied, including, without limitation, any warranties or conditions of title, non-infringement, merchantability, or fitness for a particular purpose. You are solely responsible for determining the appropriateness of using or redistributing the software and assume any risks associated with your exercise of permissions under the license.

---

## Author

Created by **Jacob Stauffer** | CISSP, GCFA, GREM, OSCP

Contributions and PRs welcome!

<a href="https://www.buymeacoffee.com/jstauffer" target="_blank"><img src="https://www.buymeacoffee.com/assets/img/custom_images/orange_img.png" alt="Buy Me A Coffee" style="height: 41px !important;width: 174px !important;box-shadow: 0px 3px 2px 0px rgba(190, 190, 190, 0.5) !important;-webkit-box-shadow: 0px 3px 2px 0px rgba(190, 190, 190, 0.5) !important;" ></a>
