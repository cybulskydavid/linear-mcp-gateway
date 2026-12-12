---
name: proving-tests-catch-it
description: Shows that a change's tests would fail if the change were wrong - by breaking the code on purpose (hand-made mutations), running new tests against the code before the change, and checking on the real database and images what tests cannot. Use after writing the tests of any change of behaviour, refactor or migration, before saying it works, and whenever a reviewer asks whether a rule is tested. Not a replacement for the project's checks, which still have to pass.
---

# Prove the tests catch it

A green suite says the code passes the tests. It does not say the tests would notice the code
being wrong. Read the project's instructions first: they name the checks, how tests run, and
what a pull request reports.

## 1. Name what could go wrong

For each rule the change adds, moves or relies on, write the one-line wrong version: a condition
dropped or inverted, a bound removed, a value swapped for its neighbour, a call left out, the
wrong key, the wrong order. One mutation per rule, aimed at what the change is about.

## 2. Break the code, one mutation at a time

- Change one place, run the test files that cover it, and restore the file, in `finally`.
- Script it: check the text you replace occurs exactly once, so a mutation cannot land in the
  wrong place or silently do nothing.
- Never commit a mutation. Afterwards, check that the working tree holds only your change, and
  run the hooks again.

## 3. Read the result

- **Caught**: a test failed. Note which.
- **Missed**: every test passed. Either the code would behave the same (an equivalent mutation:
  say why in the pull request), or a rule is untested: add a test, then mutate again.
- Never weaken an assertion, or delete a test, to make a result look better.

## 4. A test of what the code already does

A test added to a refactor, or to cover a missed mutation, pins the current behaviour. Run it on
the code before the change, in a separate worktree: it must pass there. If it fails, it describes
a change, which a refactor must not contain.

## 5. A test of a change of behaviour

Run it on the code before the change: it must fail, and for the reason the change addresses.
Read the failure; a test that fails on an import error proves nothing.

## 6. What only the real thing shows

- A migration: up and down on the real engine, from the previous revision with rows in their
  oldest shape; an upgrade from the previous release's image to this one, when there is a
  previous release; and the restore of a backup taken before the upgrade, which is how a
  deployment rolls back.
- A move or split: compare each definition's syntax tree before and after, and anything
  published (schemas, catalogs, pages) byte for byte.
- A renamed or moved module: search the whole repository, scripts and CI included, not only the
  code the type checker reads.

## 7. Report

In the pull request's testing section: each mutation and whether it was caught, the tests that
fail on the code before the change, and what was checked outside the suite. Say what was not run.
