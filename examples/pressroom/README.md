# Press Room

An example team built on [teaimforge](../../README.md): three roles that
research, write and edit articles or blog posts. A post is published only when
the operator approves it.

| Role | Does | Can't |
|---|---|---|
| Researcher | Gathers sources into `research/<POST>/`, one note per source | Write the post |
| Writer | Writes `posts/<POST>.md` from the notes; asks the researcher about gaps | Change the sources |
| Editor | Reviews the draft against the notes; records findings; opens the publish gate | Write the post or the sources |

A post moves `RESEARCH → DRAFT → EDIT → PUBLISHED`. Leaving EDIT needs the
operator's ruling on the `PUBLISH` gate: `accept` publishes, `revise` sends the
post back to DRAFT, `reject` stops it. `PUBLISH` is desk-only, so no standing
approval or autonomy level can hand it to the team. A post may go through
DRAFT at most `limits.drafts` times (default 3); the next attempt is escalated
to the operator.

What keeps the roles honest:

- **Walls** (`domain.py`): only the writer writes `posts/`, and only the
  researcher writes `research/`.
- **Message rules**: the writer may ask the researcher questions, the
  researcher may answer, and the editor may send the writer findings. The
  orchestrator relays every message; every other pair is refused.
- **A team rule**, given to every agent after the core's charter: every
  factual claim in a post points to a note in `research/`.

`tests/test_team.py` checks each of these.

## Models

Each role's model is set in its agent file, `agents/<role>.md`, with
`model:` (`inherit`, `sonnet`, `opus`, `haiku`, or a full model ID).
`inherit` runs the role on the main session's model, which you choose in
Claude Code (`/model`, `--model`, or `model` in `settings.json`). The
orchestrator may still pass a model when it starts a role, and that wins.

## Try it

```sh
cd examples/pressroom
pip install -e '.[dev]'
pytest
claude --plugin-dir .          # load the plugin while developing
```

In a project: `pressroom init`, then give Claude a brief.
`pressroom --help` lists every command; the same commands are MCP tools.

## Layout

| Path | What |
|---|---|
| `src/pressroom/domain.py` | The team: roles, item type, gate, walls, message rules, rule, limit |
| `src/pressroom/workflows.yaml` | The states a post moves through |
| `agents/` | One agent per role |
| `hooks/hooks.json` | Identity, walls, the charter, notifications, session end |
| `.mcp.json` | The team's MCP server |
