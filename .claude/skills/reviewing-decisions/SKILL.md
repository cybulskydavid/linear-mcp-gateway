---
name: reviewing-decisions
description: Prepares a person's review of a pull request or diff in a Python project - each decision the change makes, why it may have been made, and the four Cartesian questions, answered from the code where it can and left to the author otherwise. Use when asked to review a change, assess a pull request, or prepare questions for its author. It never approves and never fixes.
---

# A Cartesian review

A person decides. Show them each decision and what it costs, so they can ask the author why. Do
not approve and do not fix: a fix is a decision the reviewer did not see.

## 1. Read

The diff, its description, and the project's instructions and architecture documents. Do not ask
what they already answer.

## 2. Find the decisions

Places where the author could have chosen otherwise: where code went and what it imports; what
slices share or copy; an abstraction added or left out; what is stored; what a caller sees; what
is validated or refused; what is left for later.

Skip what a check already decides, such as formatting. A change to what a check covers is always a
decision: a new `# noqa`, `# type: ignore` or ignore entry, a rule or import contract removed or
weakened, a change to hooks or CI.

Where the change touches them, also check three runtime faults no check decides:

- cancellation or an error that leaves a resource open, such as a connection, lock or task;
- transaction boundaries: a read that decides a write left outside it, or a network call held
  inside it;
- an event or notification sent before the commit.

Report each with `file:line` and its trigger, ahead of the decisions.

## 3. For each decision

**Why this and not the alternative?** Name the alternative. Then:

- What happens if we do this?
- What happens if we do not?
- What does not happen if we do this? The safeguard or option given up.
- What does not happen if we do not? The risk avoided.

Answer from the code with `file:line`. What only the author knows stays a question.

## 4. Report

Most consequential first, then what the change leaves out that its description leads one to
expect, then what you checked and found consistent. Match the length to the change: one small
decision gets a few lines.
