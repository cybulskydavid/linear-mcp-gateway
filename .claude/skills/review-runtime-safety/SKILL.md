---
name: review-runtime-safety
description: Review gateway code, a diff or a whole package, for blocking calls in async code, resources that are not closed, unbounded growth, transaction mistakes, and validation or error handling that does not hold. Use when reviewing a change or a package, or when asked whether code is safe to run.
---

# Reviewing for runtime safety

Read the code; lint and type checks do not find these. Report only what you can show: for each
finding, give `file:line`, the input or timing that makes it fail, and what then happens. Say what
you checked and found sound, too, so the reader knows the review's reach.

## Async

- A coroutine that calls the store, an adapter or any synchronous HTTP client directly blocks every
  request. Those calls go through `anyio.to_thread.run_sync`, with `limiter=` when they reach
  Linear.
- A task started in a task group is cancelled when the group's scope is, and the code after a
  cancelled `await` does not run. Look for cleanup that is not in `finally`, and for a release that
  needs `anyio.CancelScope(shield=True)`, as `AttentionMonitor.sweep` uses.
- A background loop must survive one failed pass: it catches, logs the type, and sleeps.

## Resources

- Every engine, connection, HTTP client, advisory lock and session is closed by whoever opened it,
  in `finally` or a context manager, on the error path as well.
- Follow each one from where it is made to where it is closed. One kept on an object is closed by
  that object's `close()`, and `server.py`'s `lifespan` calls that.

## Growth

- A dictionary, list or set that lives longer than a request, on a module or a long-lived object,
  must have a bound and an eviction.
- Every query that lists rows has a `LIMIT`, and every page a maximum.
- Retries have a limit or a growing wait with a ceiling.

## Transactions

- A write happens inside `store.transaction()`. A read that decides a write is in the same
  transaction.
- No network call inside a transaction: writes are serialized across replicas, so a slow Linear
  would stall every writer.
- Something said to the outside world (a span, a notification) happens after the commit, through
  `after_commit`.

## Evidence

- Every change to an operation's state records a run event with `record_event`, in the same
  transaction, so the trail and the state cannot disagree.
- Nothing updates or deletes rows of `run_events` or `past_proposals`: they are the audit trail the
  gateway gives deployers for the AI Act's record-keeping, as `docs/architecture.md` describes.
- An event names who acted and on what, and carries no secret and no more of what an agent wrote
  than the decision needs.

## Validation and errors

- Input is validated once, where it enters: the models in `models.py` or the route. A check deeper
  in the code that repeats one, or that no input can reach, is noise.
- Each validation rule names a way it can go wrong, and a test refuses that input.
- An error message or log line never quotes what was submitted, a URL that holds a credential, or
  `str(exc)` of a library error.
- `except Exception` logs the type and is followed by a decision that is safe whatever the error.
