## Why

<!-- The problem or the need, and what is different once this is merged. For a step of the target
layout in docs/architecture.md, name the step. -->

## What changes

<!-- What a reviewer should read first, and what they may skim (moves, formatting, lock files). Say
whether this changes behaviour, and if not, how that was checked. -->

## Alternatives considered

<!-- What else could have been done, and why not. -->

## Cartesian questions

<!-- For the main decision:
- What happens if we do this?
- What happens if we do not?
- What does not happen if we do this?
- What does not happen if we do not? -->

## Evidence and oversight

<!-- Does this change what is recorded in the audit trail, what waits on a person, or an
obligation in the "AI Act" table of docs/architecture.md? If so, how. If not, say "none". -->

## Testing

- [ ] `uv run --frozen python dev/check.py` (add `--container` on Windows)
- [ ] `python dev/ratchet.py --base origin/<target branch>`
