---
name: review-cartesian
description: Prepare a person's review of a pull request or diff in this repository - the decisions it makes, why this way and not another, and the four Cartesian questions for each - checked against the target layout, the rules and the AI Act table. Use when asked to review a pull request, to prepare questions for its author, or to run a Cartesian session on a change.
---

# A Cartesian review

The reviewer is a person who decides. Your job is to show them each decision the change makes and
what it costs, so they can ask the author why. Do not approve, and do not fix: a fix you make is a
decision the reviewer did not see.

## Read

1. The change: `gh pr view <number>` and `gh pr diff <number>`, or `git diff <base>...HEAD`.
2. Its description, filled in from `.github/pull_request_template.md`. What it answers already, you
   do not ask again.
3. What it is judged against:
   - the rules in `AGENTS.md` and `CLAUDE.md`;
   - `docs/architecture.md`: "Target layout, before 1.0.0", and the "AI Act" table and "Known
     gaps";
   - the skill for its kind: `add-behaviour`, `new-migration`, `refactor-safely`.

## Find the decisions

A decision is a place where the author chose and could have chosen otherwise. Typical ones:

- where code lives, and what it may import;
- a new abstraction, or one left out;
- what is stored, and how it moves between states;
- what an agent sees: a tool's name, arguments, description and errors;
- what is recorded as evidence, and what waits on a person;
- what is validated, where, and what is refused;
- what is left out and named for later.

Leave out what a check already decides, such as formatting, types and import direction, unless
the change loosens that check. Look for that on purpose, since nothing else does: a new entry in
`[tool.ruff.lint.per-file-ignores]` or the mypy overrides, a rule taken out of `select`, a limit
raised, a contract that refuses less or an `ignore_imports` added, any new `# noqa` or
`# type: ignore` and whether its reason holds, a `# noqa` that moved off the line it exempts, and
any change to `.pre-commit-config.yaml` or `.github/workflows/`. Each one is a decision of its own.

## Ask, for each decision

- **Why this, and not the alternative you can name?** Name the alternative.
- **What happens if we do this?**
- **What happens if we do not?**
- **What does not happen if we do this?** This is the safeguard or the option the change gives up.
- **What does not happen if we do not?** This is the risk not taking it avoids.

Answer from the code what the code answers, with `file:line`. What only the author can answer
stays a question.

## Report

- One section per decision, most consequential first: what was decided, with `file:line`, the
  four questions with the answers the code gives, and the questions left for the author.
- Then what the change leaves out that its description or the target layout leads one to expect.
- Then a line on what you checked and found consistent, so the reviewer knows the reach of the
  review.

Write for the reviewer, in their language. Keep it to the decisions; a change with one decision
gets a short review.
