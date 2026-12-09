---
name: review-cartesian
description: Use to prepare a person's review of a pull request or diff - each decision it makes, why this way, and the four Cartesian questions - or questions for its author.
---

# A Cartesian review

The reviewer is a person who decides. Show them each decision the change makes and what it costs,
so they can ask the author why. Never approve and never fix: a fix you make is a decision the
reviewer did not see.

## 1. Read

1. The change: `gh pr view <number>` and `gh pr diff <number>`, or `git diff <base>...HEAD`.
2. Its description. Do not ask again what it answers already.
3. What it is judged against: `AGENTS.md`; "Target layout, before 1.0.0", the "AI Act" table and
   "Known gaps" in `docs/architecture.md`; and the skill for its kind (`add-behaviour`,
   `new-migration`, `refactor-safely`).

## 2. Find the decisions

A decision is a place where the author could have chosen otherwise:

- where code lives, and what it may import;
- a new abstraction, or one left out;
- what is stored, and how it moves between states;
- what an agent sees: a tool's name, arguments, description and errors;
- what is recorded as evidence, and what waits on a person;
- what is validated, where, and what is refused;
- what is left out and named for later.

Skip what a check decides (formatting, types, import direction), unless the change loosens that
check. No tool refuses a loosened check, so look for each of these and treat it as a decision:

- a new entry in `[tool.ruff.lint.per-file-ignores]` or the mypy overrides;
- a rule taken out of `select`, or a limit raised;
- an import contract that refuses less, or an `ignore_imports` added;
- a new `# noqa` or `# type: ignore`, and whether its reason holds;
- a `# noqa` moved off the line it exempts;
- any change to `.pre-commit-config.yaml` or `.github/workflows/`.

## 3. Ask, for each decision

- **Why this, and not the alternative?** Name the alternative.
- **What happens if we do this?**
- **What happens if we do not?**
- **What does not happen if we do this?** The safeguard or option given up.
- **What does not happen if we do not?** The risk avoided.

Answer from the code what the code answers, with `file:line`. What only the author can answer
stays a question.

## 4. Report

1. One section per decision, most consequential first: the decision with `file:line`, the four
   questions with the answers the code gives, and the questions left for the author.
2. What the change leaves out that its description or the target layout leads one to expect.
3. What you checked and found consistent, so the reviewer knows the review's reach.

Write in the reviewer's language. A change with one decision gets a short review.
