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

## Skills

| Skill | When |
|---|---|
| `add-behaviour` | before adding or changing what the gateway does |
| `new-migration` | for any change to the database schema |
| `refactor-safely` | for a change of structure, not behaviour |
| `review-runtime-safety` | to review code for async, resource, growth and validation problems |
| `review-cartesian` | to prepare a person's review: each decision, why this way, and the four Cartesian questions |

Anthropic's `mcp-builder` skill, from `anthropics/skills`, is not kept here; install it in
`~/.claude/skills/` if you want it. It is written for MCP servers in general. Where it disagrees
with this repository, this repository wins:

- Do not use MCP logging. The `2026-07-28` revision removed it.
- Never ask a client for a credential.
- Do not add a tool for each Linear endpoint. Every tool goes through governance.
