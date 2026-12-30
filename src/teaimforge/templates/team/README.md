# __TITLE__

A team for Claude Code, built on [teaimforge](https://github.com/jknyght9/teaimforge).

## Install

The plugin's hooks and MCP server run the `__TEAM__` command, so install it
first, then add the plugin to Claude Code:

```sh
pipx install __TEAM__        # or, while developing: pip install -e '.[dev]'
claude --plugin-dir .        # load this folder as a plugin while developing
```

In a project: `__TEAM__ init`, then work through Claude. `__TEAM__ --help`
lists every command; the same commands are MCP tools.

## Notifications

Gates and escalations show in Claude as they happen. To get them in Slack too,
create an incoming webhook, put its URL in an environment variable, and name
that variable in `.__TEAM__/config.yaml`:

```yaml
notify:
  slack:
    webhook_env: __PREFIX___SLACK_WEBHOOK
```

`__TEAM__ notify test` checks it.

## Layout

| Path | What |
|---|---|
| `src/__TEAM__/domain.py` | The team: roles, item types, gates, rules, walls |
| `src/__TEAM__/workflows.yaml` | The states items move through |
| `src/__TEAM__/cli.py` | The command line |
| `agents/` | One agent per role |
| `hooks/hooks.json` | Identity, walls, the charter, notifications, session end |
| `.mcp.json` | The team's MCP server |
