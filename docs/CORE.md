# teaimforge — Core Design

(Formerly Pluginforge.)

| | |
|---|---|
| Status | Draft — pre-alpha |
| Date | 2026-11-18 |
| Maintainer | Jacob Stauffer |
| First domain | Codersforge (software development) |

teaimforge is the core and template for AI team plugins. Each plugin
is a team that does one kind of work: it records what everyone does, keeps
everyone in their lane, and runs autonomously between the operator's decisions,
over an event-sourced record. A **domain
plugin** (Codersforge for software, a curriculum plugin for course development,
and so on) supplies everything specific to its field: item types, roles,
workflows, gates, checks, auditor standard and publishing targets.

The short version: **the core runs workflows; a domain defines them.**

---

## 1. What the core keeps, and what a domain supplies

| Area | Core (teaimforge) | Domain plugin |
|---|---|---|
| Principles | All of §2 | — |
| State | Hash-chained event log, the CLI engine, config loading, index, ledger, archive, private state, backups, migrations | Item types and ID prefixes; its own event types beyond the core set |
| Workflows | State-machine engine that loads workflow definitions | The workflow definitions |
| Roles and lanes | Role registry, pinned identity, lane and wall enforcement, context manifests, allowed-pairs mechanism | The roles, their lanes, walls and manifests; which pairs may talk |
| Gates | Gate engine (rulings, desk-only, channels, expiry); universal gates CHARTER, ESC, MCP, PACK, RISK | Domain gates (e.g. spec approval, final evaluation, dependency, container, run) |
| Autonomy, loops, limits | Engine and settings | Default limits |
| Coordination | Orchestrator relay, message states, wake-ups | — |
| Learning loop | Insights, promotion to rules, metrics | Example rules |
| Charter | Charter structure and change control (PRODUCT, RULES, CONVENTIONS, DESIGN, GLOSSARY, templates) | Interview questions and starter content |
| Tool and MCP layer | Per-role scoping, MCP gate, packs mechanism | Its catalog of servers and packs |
| Independent auditor | The pattern: scheduled sweeps, findings with deadlines, RISK acceptance | The standard it audits against |
| Checks | Runner and result events | The checks |
| Publishing | Adapter interface, sanitization filter, notifications, TUI | Its adapters |
| Validation | Role-evaluation framework, scenario harness | Its sample project and eval cases |

### Examples of the split

| | Codersforge | A curriculum plugin |
|---|---|---|
| Item types | Epic, Feature, Bug, Chore, Refactor, Spike, Security finding | Course, Module, Reading, Lesson, Lab, Assessment |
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
    item_types=(ItemType("feature", "FEAT"), ...),  # name, ID prefix, primary file
    item_schema={...},  # front-matter fields beyond the core's
    archivers=("presenter",),  # team roles that may archive, beside the core roles
    migrations=(),  # Migration steps for older records (see Migrations)
    # later features add: workflows, gates, checks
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

The `identity` PreToolUse hook (`teaimforge.identity.identity_hook`) joins the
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

### Items

An item type has a name, an ID prefix, the path of its primary file under the
state folder (default `active/{id}/spec.md`), its initial state, and the body a
new file starts with. IDs are `<PREFIX>-<NNNN>`, allocated one past the highest
ever created for that prefix, inside the store's write lock, and never reused.
The core reserves some names: a domain's item types may not be named
`insight`, `lesson`, `person` or `message`, nor use the prefixes `INSIGHT`,
`LESSON`, `PERSON` or `MSG`.

An item type may name a **parent**: the front-matter field that holds the
parent's ID and the types allowed as parents, as in
`ItemType("lab", "LAB", parent=Parent("module", ("module",)))`. Creating the
item checks that the parent exists, is one of those types and is not archived;
`required=True` refuses an item without one. The core then lists children
(`list --parent ID`), shows them (`show`), gives the ledger a parent column
titled by the team, and offers the workflow check `children_in:STATE[,STATE…]`:
every child is in one of those states (an archived child counts as the state it
was archived from), and there is at least one child unless the list ends in `?`.

The primary file starts with front-matter: the core keys `schema`, `id`,
`title`, `type`, `state`, then the domain's `item_schema` fields in order, then
`created`. Values are written as JSON scalars and lists, which YAML reads, so
the file is stable to diff. Unknown keys are errors. Everything in the
front-matter can be rebuilt from the log; the body belongs to the roles.

`teaimforge.items.Items` creates, renames and assigns as one identity. Each
call reads the log, appends its event and then writes the file, all under the
lock. `created` carries `kind`, `path` and the domain fields; `renamed`
carries `from` and `to`; `assigned` carries `role` and `task?`. Only the
domain's team roles take assignments.

### Workflows

A domain ships its workflows as a YAML file in its package and registers the
named checks the file uses. The YAML says which transitions exist and what each
requires; the checks are tested Python. The core loads the file strictly
(unknown keys, unknown checks, bad arguments, unreachable states and dead ends
are all errors), and each domain's tests load its shipped file, so a broken
workflow fails CI rather than a user's session.

```yaml
schema: 1
workflows:
  feature:
    initial: INTAKE
    terminal: [DONE, ARCHIVED]
    park: true          # default; false means it can never be PARKED
    abandon: true       # default
    abandon_requires: []  # e.g. ["gate:ABANDON"]
    transitions:
      - {from: SPEC, to: PLAN, requires: ["gate:G1"]}
      - {from: VERIFY, to: BUILD, requires: [findings_open]}
      - {from: DONE, to: ARCHIVED, via: archive}   # only that command makes it
```

Two transitions with the same `from` and `to` are alternatives: either one's
requirements are enough. A gate authorizes one transition; after that, a new
gate is needed.

| Built-in check | Passes when |
|---|---|
| `gate:KIND` | The item's latest `KIND` gate is ruled one of its `passing` rulings and has not been used |
| `gate_revise:KIND[/target]` | The latest `KIND` gate is ruled `revise` (with that target) and has not been used |
| `gate_ruled:KIND=ruling` | The latest `KIND` gate is ruled exactly that and has not been used |
| `gate_pending:KIND` | A new `KIND` gate is open and waiting for a ruling |
| `gate_if_opened:KIND` | No `KIND` gate was opened, or the latest one was accepted |
| `field_in:name=a,b` | The item's front-matter field is one of the values |
| `children_in:STATE[,STATE…][?]` | Every child is in one of the states; at least one child unless `?` ends the list |

A domain adds its own (`findings_open`, `pr_merged`, …). `pending_check` marks
a condition the domain cannot evaluate yet: it always refuses, with reason
`condition_unavailable`, so nothing passes by default.

Every workflow also has `PARKED` (from any open state, back only to where it
came from) and `ABANDONED` (from any open state, terminal), both needing a
note, unless the workflow turns them off.

**Project changes can only tighten.** `config.yaml` `workflows` may add
requirements to an existing transition (`require`), or insert a new state into
one (`insert`): A → NEW gets the new requirements and NEW → B keeps the
original's. Neither can add a way around a requirement. Changing it is a
desk-only operator decision.

```yaml
workflows:
  feature:
    require:
      - {from: BUILD, to: VERIFY, requires: [checks_pass]}
    insert:
      - {state: PEER_REVIEW, between: [DOCS, PRESENT], requires: ["gate:PEER"]}
```

`teaimforge.workflow.to_markdown` renders the workflows as Mermaid diagrams
and condition tables, so a domain's docs are generated, not hand-kept.

### Gates

A gate is a decision only the operator can make. A domain declares its gate
kinds (`GateKind`): the name and its own rulings; whether it is a project gate
(not on an item); which item types it applies to; which rulings pass a plain
`gate:KIND` condition (`passing`, default `accept`); revise targets that must
be given with `revise`; and which rulings need a note, a `review_by` date
(after today) or a `party` (who a risk is shared with or transferred to).

| Rule | Enforced by `teaimforge.gates.Gates` |
|---|---|
| Who rules | Only the `operator` identity (exit 2, `operator_only`) |
| How often | Once; deciding again means opening a new gate (`n + 1`) |
| One at a time | A second gate of the same kind on the same item is refused while the first is open |
| Desk-only | Refused from `claude-app`, `slack`, `ntfy` or `forge` (exit 2, `desk_only`) |

Desk-only is decided when the gate opens, from the domain's `desk_only`
baseline plus `config.yaml` `notify.desk_only`. Entries are `KIND` or
`KIND-<severity>`. Every gate on an item of a type in the domain's
`desk_only_item_types` is desk-only, whatever its kind. A project can add
entries but never remove the baseline's.

Gate IDs are `<ITEM-ID>:<KIND>:<n>`, or `<KIND>:<n>` for a project gate.
Workflows refer to gate kinds (`gate:G1`), and a workflow may require gates to
abandon an item (`abandon_requires`).

### Findings and insights

A **finding** is a problem a reviewing role raises against an open item. The
domain names who may raise them (`finding_sources`; the operator always may)
and the severity scale (`severities`). Finding IDs are `<ITEM-ID>:F<n>`.

| Rule | Enforced by `teaimforge.findings.Findings` |
|---|---|
| Raising | Only `finding_sources` or the operator; only on an open item; `--at` is a relative `path`, `path:line`, `path#anchor` (a slide or question) or `path@mm:ss` (a time in a recording); no `..`, no spaces |
| Resolving | Once, as `fixed`, `accepted` or `invalid`, by the role that raised it or the operator; `verified_by` records who |
| Accepting | Only the operator, and never for `no_accept_sources` (the domain manages that risk elsewhere) |

An **insight** is what the team learned, recorded by any role as
`INSIGHT-<NNNN>` with tags (lower-case words joined by hyphens, at most 10) and
optionally the item it came from. Tags are how context loading finds insights
later. (Insights were called lessons before core 0.17; a lesson is a curriculum
team's unit of teaching.)

`teaimforge.views.describe_item` assembles everything the log says about an
item (gates, findings, insights and state history) for a `show` command.

### Messages

Roles never address each other directly. The orchestrator relays each message
and records it with `teaimforge.messages.Messages.send`, naming the team role
it came from and the role it goes to. The domain's `message_rules`
(`MessageRule(sources, targets, kinds)`, `*` for any team role) say which pairs
may talk, in which kinds; `config.yaml` `messaging.pairs_remove` (`from>to`)
can remove pairs but never add one.

| Rule | Enforced |
|---|---|
| Who sends | Only the `orchestrator` identity (exit 2, `orchestrator_only`) |
| Denied pair | Recorded as a `msg` with `outcome: blocked`, `reason: pair_denied`, then refused (exit 2) |
| Answers | An `answer` with `reply_to` must go from the original recipient back to its sender; its outcome is `answered` |
| Body | 1-8 KiB of UTF-8; larger content goes in a file, referenced by path |
| States | `sent` → `delivered` (orchestrator) → `acked` or `snoozed` (the recipient); a snoozed message is delivered again once `until` passes |

### Walls

A wall is something certain roles may not read or write. A domain declares its
walls (`Wall`): who is restricted (`applies_to`, with `*` for every agent role,
less `exempt`; the operator never is), path patterns denied for reading and
for writing, item types the restricted roles may not write through the CLI,
and the item states during which `{item}` patterns apply.

Patterns are relative to the repository root, or start with `~/` for the
user's home. `{state}` is the state folder, `{item}` an item ID, `*` one path
segment and `**` any depth:

```python
Wall("verifier", ("verifier",), read=("{state}/active/{item}/notes/**",), while_states=("VERIFY",))
```

**Walls about an item's content.** Content an item works on lives at product
paths its ID does not spell, so a wall can follow the item's fields. `about`
lists item types; for each live item of those types (in `while_states`, if
given) the core fills in `{field:NAME}` from the item, `{parent}` with its
parent's ID, `{parent.field:NAME}` from its parent, and `{item}` with its own
ID. While an assessment is in review, the reviewer may not read its module's
lessons:

```python
Wall(
    "blind-review",
    ("reviewer",),
    read=("{parent.field:path}/lessons/**",),
    while_states=("REVIEW",),
    about=("assessment",),
)
```

A value that is missing, absolute, has a `..` part or contains `*`, `{`, `}` or
a backslash skips the pattern for that item: a missing value never widens a
wall. Archived items raise no walls. Field names must be in the item schema,
and `{parent…}` needs every type in `about` to have a parent.

**The team wall.** Besides a domain's own walls, the core adds one to every
team: its state folder belongs to its own roles and the operator. An agent with
no role in the team (another team's agent, or a general-purpose agent such as
Explore) may not read or write anything under `{state}/`. The wall is named
`team`, and a domain may not declare a wall of that name. Another team still
reads this one through its read-only commands (`show`, `list`), which do not go
through the hook.

Every refusal writes a `wall_violation` event (`wall`, `action`, `attempted`,
`denied: true`, and `agent_type` for an agent with no role) and exits 2 with
reason `wall`. Item writes are checked inside `Items` and `Findings`; file
access is checked by `teaimforge.walls.lane_guard_hook`, a PreToolUse hook for
Read, Write, Edit, MultiEdit, NotebookEdit, Glob, Grep and the paths a Bash
command names.

Limits: a search started above a walled folder is not blocked, and a Bash
command can reach a path without naming it. Agent definitions keep each role's
tools narrow; the hook is the backstop, and it logs every attempt.

### Index

`<state_dir>/.index.sqlite` is a query cache generated from the log, and safe to
delete. It records the log's size and the hash of its last line; when either
differs, `teaimforge.index.Index` rebuilds it from a full replay before
answering, writing a new file and renaming it into place. Queries return items
in ID order and always equal a direct replay of the log (`index.replay`).

`Index.reindex` rebuilds it and repairs the item files: a front-matter `state`
or `title` that disagrees with the log is rewritten (the log wins), and a
missing primary file is recreated from the log with its type's starting body.

### Ledger

`teaimforge.ledger.Ledger` generates two readable views from the log:
`LEDGER.md` (what needs the operator, then items in progress, planned, parked,
done and abandoned) and `insights/INSIGHTS.md` (every insight, and insights by
tag). Nothing in them depends on the clock, so the same log always produces the
same bytes; a check regenerates them in memory and compares, which also catches
hand edits. Archived items are counted, not listed, so the ledger stays short.

### Archive

`teaimforge.archive.Archiver` rolls a closed item up into `archive/<ID>.md`
and removes its folder. An item is archivable from any state that has a
`via: archive` transition in its workflow (usually `DONE` and `ABANDONED`).
Only the core roles and the domain's `archivers` may archive, and walls on the
item type still apply.

The rollup holds the item's front-matter, its history, gates, findings and
insights, then every text file from its folder in a fenced block. Any other
file (a screenshot attached as evidence, say) is copied to
`archive/<ID>.files/` and listed in the rollup with its size and SHA-256, so
the one hash the log records covers it too. Links, and files over
`limits.state_file_mb` (default 5), are refused rather than skipped, so nothing
is lost silently; anything that large is content and belongs in the product
repository.

The rollup cannot be rebuilt from the log, so it is written before the `state`
event, which records its path and SHA-256; the folder is removed last. Running
`archive` again finishes an interrupted run. An archived item is frozen: rename,
assign, gates and moves are refused, and `reindex` reports a missing or altered
rollup, or kept file, instead of rewriting it.

The lane-guard hook also refuses a Write into the state folder larger than
`limits.state_file_mb`, so a large file never gets there in the first place.

### Migrations

Schema versions live in `teaimforge.versions`: events (`v`), item
front-matter (`schema`) and `config.yaml` (`schema`). Events are at version 2
(lessons became insights), config at 2 (the `forge` section became `publish`;
a config with both is a DATA error, `config_conflict`), front-matter at 1. A reader of version N
accepts every record of version N or lower: each reader calls `upgrade()`
before validating, which applies the core's migrations and then the domain's,
one step at a time, so the rest of the core only ever sees current records. An older
record with no migration path is a DATA error (`migration_missing`); a newer one
says to upgrade the release.

```python
Migration("events", 0, rename_role_to_actor, "role became actor")
```

A `Migration` upgrades one record of a kind from `from_version` to
`from_version + 1`. Each kind's migrations, the core's and the domain's
together, must form an unbroken chain ending at the current version, or the
domain refuses to build; the core owns events 1 → 2, so a domain's own event
migrations end at 1. A migration cannot change an event's `id`, `ts` or `prev`.
A run also backs up and removes generated files a core change retired
(`lessons/LESSONS.md`).

`teaimforge.migrate.Migrator` makes the upgrade permanent. `plan()` is
read-only and names what is old. `run()` is operator-only and, under the store
lock: copies every file it will change into `migrations/<UTC time>/`; rewrites
the log with the same IDs and timestamps and a fresh hash chain; rewrites old
item front-matter and `config.yaml` (an old config's comments stay in the
copy); and appends a `migrated` event with the backup's path and the old log's
last hash. With nothing old it does nothing. Archive rollups are never
rewritten; they are upgraded on read.

### Private state and backups

`init_project` makes the state folder a git repository of its own (when git is
installed), with a `.gitignore` for the lock, the index cache and interrupted
writes. The product repository ignores the folder, so the two never share
history.

`teaimforge.backup.Backups` is operator-only. `create(to, recipients, project)`
streams a gzipped tar of the state folder, git history included, straight into
`age`, so no unencrypted copy touches the disk, and writes
`<to>/<project>-<UTC time>.tar.gz.age` (mode 0600). It refuses a folder inside
the project, a link in the state folder, and recipients that are not age or SSH
public keys. Files are hashed and copied in chunks, so a large one is never
read whole into memory. The archive ends with `BACKUP.json`: the team's name
(key `forge`), the time, the log's event count and last hash, and every file's
SHA-256. A `backed_up` event records
it, including whether the chain verified.

`restore(archive, identity_file)` never writes over an existing state folder.
It decrypts into a private folder beside it, accepting only regular files under
`state/`, checks every file against the manifest and the log's chain against
the recorded last hash, then moves the folder into place and records
`restored`. Without `age` installed, both exit 3 (`age_missing`).

### Autonomy, runs and escalation

How much a team does without asking is set per project, and an item can be
held lower (never higher):

| Level | The team… |
|---|---|
| `supervised` | asks before every workflow move: a move needs the operator's go-ahead (`go ID`) |
| `gated` (default) | works freely between gates; the operator rules every gate |
| `delegated` | gated, plus standing approvals for routine decisions (§ Standing approvals and signals) |
| `unattended` | delegated, and wakes on a schedule or a signal |

Three rules hold at every level. **Some decisions never delegate:** gates are
always the operator's, and desk-only gates and item types stay at the desk.
**Lowering is immediate, raising is not:** the operator or the orchestrator may
lower autonomy at once; only the operator raises it, and only at the desk.
**Silence is never consent:** a move waiting on a go-ahead is escalated, and an
escalation on an item left unanswered for `escalation.park_after` (default 24 h)
parks the item. Nothing is ever approved by default. Moves to `PARKED` and the
operator's own moves never need a go-ahead.

A **run** is one wake-up of the team. `run start` (orchestrator or operator)
parks what went unanswered and returns the work plan: every open item, its
level, where it may go next and what it waits on. `run end` closes it with an
outcome (`done`, `blocked`, `budget`, `error`). Starting a run on a schedule or
a signal is left to the caller (a scheduled task, cron); the core records it.

**Budgets warn by default; the operator can make them hard.** While a run is
open, the lane-guard hook counts every tool call in `.run.json` (not committed,
not backed up). The first time a run passes `limits.run_tool_calls` or
`limits.run_minutes`, the core records a `budget` event and an escalation, and
the hook shows a warning. Tokens cannot be seen by a hook, so roles report them
(`budget report ID --tokens N`); passing `limits.tokens_per_item` is recorded
the same way. What happens next is `limits.budget_mode`:

| `budget_mode` | Past a run budget | Past an item's tokens |
|---|---|---|
| `warn` (default) | Work goes on | Work goes on |
| `enforce` | The hook refuses every further tool call from team roles; the orchestrator stays free to report and end the run, and the next run starts afresh | The team cannot move the item (parking is allowed) until the operator raises the limit or moves it |

The operator is never stopped.

**Retry limits do stop a loop.** A domain maps states to `build_attempts` or
`verify_cycles` (`Domain.entry_limits`); a move into such a state beyond its
limit is refused and escalated. The operator is never refused.

**Escalations** are said once: raising one whose subject is already open records
nothing new. `inbox` lists what waits on the operator: gates to rule and open
escalations. A go-ahead resolves the escalation that asked for it; the operator
resolves others by hand. Delivering escalations to a phone or a chat is the
notification adapters' job, outside the core.

### Standing approvals and signals

**A standing approval** is a decision the operator makes once, at the desk, for
a class of routine decisions, until a required expiry (at most a year ahead)
and optionally under a cap:

```
approval grant chore-merges --covers "gate:G2=accept@chore" --until 2027-03-01 --max 5/day
```

It covers `gate:KIND=RULING`, optionally `@TYPE` (a team role then rules such a
gate with `gate rule ID RULING --under NAME`), or `action:NAME`, an action the
team declares in `Domain.actions` (the team asks with `approval use NAME`
before taking it; the core records the use, or refuses and escalates once).
Approvals apply only to items at `delegated` or `unattended`. They never cover
a desk-only gate kind, a desk-only item type, or a ruling that needs a review
date, a party or a revise target. Every use is an `approval` event naming the
approval; revoking (any channel) is immediate. A team declares no plain-move
approvals: at `delegated`, moves between gates never needed asking.

**A signal** is something from outside the team that it should react to. The
operator declares sources and kinds under `signals` in `config.yaml`, and what
each becomes: an item of a type (a repeated `--ref` while that item is open
creates nothing new), an escalation, or only a wake-up. Undeclared ones are
refused. Signals are posted (`signal post SOURCE KIND --summary ... --ref ...`)
by the **intake** role, for cron jobs and CI scripts, which may post signals
and run read-only commands, nothing else, and is never an agent; or by the
orchestrator or the operator.

**Waking up.** The core never runs on its own. `run due` exits 0 when an
`unattended` team should wake (a signal since the last run started, or
`schedule.every` since then) and 1 otherwise, so a scheduled task or cron line
can do `run due && <start the orchestrator>`.

### Command line

`teaimforge.cli.App` is the command line every team shares. A team builds one
from its `Domain` and exposes `App.main` as its entry point:

```python
APP = App(
    DOMAIN,
    version=__version__,
    description="Codersforge: a gated, multi-agent product team for Claude Code.",
    new_options=_new_options,  # extra options on `new`
    new_fields=_new_fields,  # turn them into the new item's front-matter, or refuse
    list_filters=("epic",),  # `list --epic ID`
    show_fields=("priority", "severity", "epic"),  # printed by `show` when set
)
```

The core supplies `init`, `new`, `move`, `rename`, `assign`, `show`, `list`,
`ledger`, `reindex`, `archive`, `verify`, `migrate`, `backup`, `restore`, `go`,
`inbox`, and the `gate`, `finding`, `insight`, `msg`, `autonomy`, `run`,
`escalation`, `budget`, `approval`, `signal` and `hook` groups. A team adds commands of
its own, or replaces a core one, with `commands=(Command(...),)`. A command
marked `writes=False` runs without a pinned identity and must write nothing;
every other command resolves the identity before it does anything, so a
refusal comes first.

### Config

`<state_dir>/config.yaml` has a core part and a domain part, validated together.
Unknown keys anywhere are rejected (exit 5), so a typo is never silently ignored.

| Core keys | Meaning |
|---|---|
| `schema` | Config schema version (2) |
| `project` | Project name |
| `autonomy` | Starting level: `supervised` \| `gated` \| `delegated` \| `unattended` (§ Autonomy, runs and escalation) |
| `limits` | Retry limits (`build_attempts`, `verify_cycles`), run budgets (`run_minutes` 120, `run_tool_calls` 500, `tokens_per_item`) and whether they warn or stop work (`budget_mode`: `warn` or `enforce`), and `state_file_mb` (default 5), the largest file the state folder takes |
| `signals` | Which sources may post which kinds of signal, and what each becomes: `{becomes: item, type: TYPE}`, `{becomes: escalate}` or `{becomes: wake}` (§ Standing approvals and signals) |
| `schedule` | `every` (e.g. `6h`, default none): how often an unattended team wakes without a signal |
| `escalation` | `park_after` (default `24h`): how long an escalation on an item waits before the item is parked |
| `models` | Model per role |
| `messaging` | Pairs removed from the domain's matrix; urgent escalation time |
| `notify` | Notification adapters and desk-only gates |
| `workflows` | Stricter-only workflow changes for this project (see Workflows) |
| `publish` | Where the team's work is published (a git host, an LMS): adapter `kind`, `repo`, `mode`, `sanitize`. Was `forge` before config schema 2 |
| `backup` | `recipients` (age or SSH public keys) and `dir` for `backup` |

Codersforge adds `packs`, `checks`, `coverage_min_changed_lines`, `mcp`,
`security` and `quality`.

### Events

Core event types: `created`, `renamed`, `state`, `assigned`, `gate_opened`,
`gate_ruled`, `finding`, `finding_resolved`, `insight`, `msg`, `msg_state`,
`check_run`, `sync`, `budget`, `wall_violation`, `agent_start`, `agent_stop`,
`tool_use`, `migrated`, `backed_up`, `restored`, `run`, `autonomy`, `go`, `escalation`, `approval`, `signal`. A domain adds its own (Codersforge adds `commit` and `pr`).
The envelope, hash chain and write rules are core and identical for every
domain.

---

## 4. How a domain gets the core

teaimforge is published on PyPI. A domain plugin depends on it like any other
package and pins a minor version until 1.0, when the API settles:

```toml
dependencies = ["teaimforge>=0.19,<0.20"]
```

- The domain imports from `teaimforge` and supplies a `Domain`; it never
  copies or patches the core.
- teaimforge's CI runs the core's tests on every supported Python; a domain's
  CI runs its own tests against the pinned core.
- A core change ships as a teaimforge release first. A domain then raises its
  pin and adopts the change. While developing both together, install the core
  from its checkout: `pip install -e ../teaimforge`.

Until 0.19, each domain carried a vendored copy of the core as
`<package>._core`. Codersforge 0.1.0 and earlier were built that way.

---

## 5. Core build plan

| Feature | State |
|---|---|
| Errors, exit codes, output (JSON and terse human) | Done |
| Domain definition (`Domain`) | Done — name, state dir, env prefix, event types, config schema |
| Config: strict, domain-extensible loading; root discovery; `init` | Done (FEAT-0013) |
| Event store: locked, fsynced, hash-chained append; ULIDs; envelope validation; `verify`; streaming reader | Done (FEAT-0002) |
| Command line: core `App` with team hooks | Done |
| Role identity: core roles, pinning, `identity` hook | Done (FEAT-0003) |
| Items and IDs: item types, allocation, front-matter, create/rename/assign | Done (FEAT-0004) |
| Workflow engine: YAML definitions, named checks, PARKED/ABANDONED, stricter-only overrides, generated docs | Done (FEAT-0005) |
| Gates: kinds with their own rulings, open/rule/list, operator-only, desk-only baseline and item types, abandon gates | Done (FEAT-0006) |
| Findings and insights; item view for `show` | Done (FEAT-0007) |
| Messages: relay, allowed pairs, blocked attempts on the log, states | Done (FEAT-0008) |
| Walls: information barriers and protected files, item-write checks, lane-guard hook | Done (FEAT-0009) |
| Index: SQLite cache, freshness check, list queries, reindex repairs | Done (FEAT-0010) |
| Ledger: LEDGER.md and INSIGHTS.md, byte-for-byte staleness check | Done (FEAT-0011) |
| Archive: rollup with recorded hash, frozen archived items, resumable | Done (FEAT-0012) |
| Migrations: upgrade on read, `migrate` with backup and re-chained log | Done (FEAT-0014) |
| Private state: own git repository, age-encrypted backup, verified restore | Done (FEAT-0015) |
| Insights (renamed from lessons), reserved core names, the team wall | Done (0.17) |
| Parent links and `children_in`; index and ledger by parent | Done (0.18) |
| Wider `--at`, walls about an item's content, `publish` config key, binary files in archive and backup | Done (0.19) |
| Autonomy levels and go-aheads, runs, budgets (warn or enforce), retry limits, escalation and parking | Done (0.20) |
| Standing approvals, signals, the intake role, `run due` | Done (0.21) |
| Standing items and target times (operations teams) | When Cohortforge or Labforge needs them |
| Signed identity for MCP calls | With the MCP server |

---

## 6. Open questions

1. **One project, two domains:** can a repository use two domain plugins at
   once (for example, a course that ships software)? Proposed: yes — each has
   its own state folder and CLI; they do not share events.
