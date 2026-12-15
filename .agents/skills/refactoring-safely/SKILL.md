---
name: refactoring-safely
description: Changes a Python project's structure without changing its behaviour - moving or renaming modules, splitting a function or class, extracting a vertical slice, clearing lint or type exemptions - and shows that nothing else changed. Use for any change meant to keep behaviour as it is. Not when a test has to assert something new, which makes it a change of behaviour (adding-behaviour).
---

# Refactor without changing behaviour

A refactor is reviewed as "nothing changed", so a change of behaviour inside it goes unreviewed.
Read the project's instructions first, and any layout it is moving to.

## Keep

- Behaviour, including wrong behaviour. Report a bug with its trigger, and fix it separately.
- Every test and assertion. A test may move or change its imports; a new expected value means the
  change is not a refactor.
- Public names and signatures, error types, stored data, and the names of logged or recorded
  events.
- Every exemption that still exempts something, and no new one.

## Where code belongs

In vertical slices: what changes together stays in one slice; slices do not import one another;
`shared` holds only code with no business meaning. Two similar business rules are not a reason to
join two slices.

## Steps

1. Run the project's checks and note the number of passing tests. If tests do not cover what you
   will move, add tests of the current behaviour first.
2. Move files with `git mv`. Split before moving. When commits are authorized, keep moves apart
   from edits.
3. For a pure move, compare each file's `ast.dump` before and after, imports aside.
4. Move lint, type and import-rule settings with the code they apply to. Never loosen an import
   rule to get there.
5. Run the checks again: they pass, with the same tests.
6. Report what moved where, what you left alone, and how you showed nothing else changed.
