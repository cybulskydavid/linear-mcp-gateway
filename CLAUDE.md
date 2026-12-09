# Claude Code instructions

The rules for this repository, shared with every assistant:

@AGENTS.md

## Hooks

Hooks in `.claude/settings.json` hold you to part of these rules:
- a Python file is formatted and linted as soon as you write it;
- an edit to a migration revision that is on `origin/main` or an `origin/feat/X.Y.Z` branch is
  refused;
- before you finish, the pre-commit hooks run on what changed since the branch point with the
  upstream branch, or else with the nearest of those branches. They check the whole tree after a
  removal, after a change to the checks' configuration, or when no branch point can be found.

They do not run the tests. They are a convenience, not the boundary: they watch the edit tools, not
files changed through the shell, and a hook that fails lets the work through. CI is the boundary.

## Anthropic's `mcp-builder` skill

Anthropic's `mcp-builder` skill, from `anthropics/skills`, is not kept here; install it in
`~/.claude/skills/` if you want it. It is written for MCP servers in general. Where it disagrees
with this repository, this repository wins:

- Do not use MCP logging. The `2026-07-28` revision removed it.
- Never ask a client for a credential.
- Do not add a tool for each Linear endpoint. Every tool goes through governance.
