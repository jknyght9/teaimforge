# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). Until 1.0, a minor version may
change the API; team plugins should pin one (`teaimforge>=0.23,<0.24`).

## [Unreleased]

### Changed

- `docs/how-it-works.html` says where each role's model is chosen.

## [0.23.1] - 2026-12-31

Documentation, an example team, and template fixes. No API change and no
migration.

### Added

- Models are set where Claude Code reads them: `new-team` writes
  `model: inherit` into every agent file, and the generated tests check that
  each agent names one valid model. CORE.md (§ Models) and the generated
  README say how per-role and global models are chosen.
- `docs/how-it-works.html`: a plain-language explainer, with a step-through of
  a task moving through a team and a guide to starting one.
- `examples/pressroom`: a complete three-role example team (researcher, writer,
  editor) with its agents, hooks and tests. The core's tests build its
  definition.

### Changed

- The documentation uses a generic `acme` team in its code examples and no
  longer refers to other planned teams; CORE.md keeps Codersforge as the
  example of what a domain supplies.

### Fixed

- The `new-team` template's worker agent said to send messages with
  `msg send`, which only the orchestrator may run; it now asks through its
  report, which the orchestrator relays. The reviewer agent shows the required
  `--severity` for `finding add`, and the template's README lists the charter
  hook.

## [0.23.0] - 2026-12-30

Every agent on every team now starts with the same rules, and the record
refuses secrets. No migration is needed; a team adds `hook charter` to its
plugin's hooks to give its agents the charter.

### Added

- The charter: `hook charter`, run on SessionStart and SubagentStart, gives
  the agent the core's rules (the record and its one door, lanes, where
  instructions come from, no secrets, no personal data, honest reports, the
  operator's desk), then the team's own (`Domain.rules`). A team adds rules;
  it cannot remove the core's. Outside the team's project it prints nothing.
- No secrets in the record: an event that holds something shaped like a
  credential (private keys; age, AWS, GitHub, Anthropic, OpenAI, Slack,
  Google, Stripe, PyPI and npm keys and tokens; Slack webhook URLs; JWTs) is
  refused (`secret_in_record`, exit 2) and recorded as `secret_rejected`, with
  the kind of secret and the event type but never the value.
- `notify.about` accepts `secret_rejected` (urgent).
- `teaimforge new-team` wires `hook charter` into the generated plugin and
  gives the generated domain an example rule.

## [0.22.0] - 2026-12-10

A cleaner base for new teams: nothing in the core is specific to one team any
more, and every setting does something. Run `migrate` once after upgrading.

### Changed

- A team declares its own limits (`Domain.limits`, added to the `limits`
  section), and `Domain.entry_limits` names one of them. `build_attempts` and
  `verify_cycles` are no longer core settings.
- `publish` and `models` are no longer core settings; a team that uses them
  declares them in its `config_schema`.
- The `forge` rulings channel is no longer the core's; a team adds remote
  channels with `Domain.channels`.
- A backup's manifest names its team under `team` (older backups, which say
  `forge`, still restore).

### Added

- Notifications (`notify.about`, default gates opened and escalations). Claude
  shows them in the session through `hook notify` (SessionStart and
  UserPromptSubmit); Slack gets them through an incoming webhook named by
  `notify.slack.webhook_env`, after each writing command, with `notify.quiet_hours`
  holding all but urgent ones. `notify send` and `notify test`; a `notified`
  event records each delivery.
- `hook session-end` removes the session's signing key.
- `teaimforge new-team NAME`: a working team plugin to start from (package,
  domain, workflows, command line, MCP server, agents, hooks, CI), whose tests
  pass as generated.
- A team's MCP server, provided by the core (`teaimforge[mcp]`):
  `teaimforge.mcp_server.serve(app)` offers each of the team's commands as a
  typed tool, built from the command's arguments, run in-process under the
  signed identity. `App.run_as` runs a parsed command as a given identity, and
  `identify` accepts the names a tool may go by.
- `messaging.urgent_escalate_after` now works: an urgent message not
  acknowledged in time is escalated, once, at the next `run start`.

### Removed

- `notify.digest` and `notify.adapters`, which nothing used (config schema 3;
  `migrate` removes them).

## [0.21.0] - 2026-12-07

The two upper autonomy levels now mean something: `delegated` uses standing
approvals, and `unattended` wakes on signals and a schedule. A team's MCP
tools get signed identity. No migration is needed.

### Added

- Standing approvals: `approval grant NAME --covers ... --until DATE [--max N/day]`
  (operator, at the desk), `approval revoke`, `approval list`. An approval
  covers `gate:KIND=RULING[@TYPE]`, ruled by a team role with
  `gate rule ID RULING --under NAME`, or `action:NAME` for an action the team
  declares (`Domain.actions`), asked for with `approval use`. Approvals apply
  only at `delegated` or `unattended` and never cover desk-only gates,
  desk-only item types, or rulings that need a review date, party or target.
- Signals: sources and kinds declared under `signals` in `config.yaml` become
  an item, an escalation or a wake-up; `signal post`. Repeats of an open
  item's `--ref` add nothing.
- The `intake` core role, for cron jobs and CI scripts: posts signals and runs
  read-only commands, nothing else; never an agent.
- `run due`: exit 0 when an unattended team should wake (a signal, or
  `schedule.every`), 1 otherwise.
- Signed identity for a team's own MCP tools: the identity hook strips any
  identity a caller supplies on the team's MCP tools and adds one signed with
  a per-session key (HMAC-SHA256, bound to the tool, its arguments, 60
  seconds and the call's ID). A team's server calls `identify()` first: writes
  without a valid signature are refused and recorded (`identity_rejected`);
  read-only tools run without one. Keys live in `<state>/.identity/`, which is
  not committed, not backed up and walled from every agent role.
- Config: `signals`, `schedule.every`. Events: `approval`, `signal`,
  `identity_rejected`.

## [0.20.0] - 2026-12-03

Teams can now run on their own at a level the operator chooses, and say when
they are blocked. No migration is needed; existing projects stay at `gated`.

### Added

- Autonomy levels: `supervised`, `gated` (default), `delegated` and
  `unattended`, per project, with items held lower. Lowering is immediate;
  only the operator raises, at the desk. `autonomy show`, `autonomy set`.
- Go-aheads: at `supervised`, a move needs the operator's `go ID`. A move
  without one is refused and escalated once.
- Runs: `run start` parks items whose escalations went unanswered and returns
  the work plan; `run status`; `run end` with an outcome.
- Budgets: tool calls and minutes per run (counted by the lane-guard hook),
  and self-reported tokens per item (`budget report`). By default they warn
  and work goes on. With `limits.budget_mode: enforce`, a run past its budget
  refuses further tool calls from team roles (the orchestrator can still
  report and end the run), and an item past its tokens cannot be moved by the
  team until the operator raises the limit. The operator is never stopped.
- Retry limits: a domain maps states to `build_attempts` or `verify_cycles`;
  a move past the limit is refused and escalated (`Domain.entry_limits`).
- Escalations, said once per subject: `escalation raise`, `escalation
  resolve`, and `inbox` for everything waiting on the operator. An
  escalation left unanswered past `escalation.park_after` parks its item.
- Config: `limits.run_minutes`, `limits.run_tool_calls`,
  `limits.budget_mode`, `escalation.park_after`. Events: `run`, `autonomy`, `go`, `escalation`.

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
