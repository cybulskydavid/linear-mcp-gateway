---
name: review-runtime-safety
description: Use to review gateway code, a diff or a package for blocking async calls, unclosed resources, unbounded growth, transaction mistakes, and validation or errors that do not hold.
---

# Review for runtime safety

Lint and type checks do not find these; read the code. Report only what you can show: for each
finding, `file:line`, the input or timing that makes it fail, and what then happens. End with what
you checked and found sound.

## Async

- A coroutine never calls the store, an adapter or a synchronous HTTP client directly. Those calls
  go through `anyio.to_thread.run_sync`, with `limiter=` when they reach Linear.
- Cleanup after an `await` that can be cancelled is in `finally`. A release that must finish
  despite cancellation runs in `anyio.CancelScope(shield=True)`, as `AttentionMonitor.sweep` does.
- A background loop survives a failed pass: it catches, logs the exception's type, and sleeps.

## Resources

- Whoever opens an engine, connection, HTTP client, advisory lock or session closes it, in
  `finally` or a context manager, on the error path too.
- Follow each from where it is made to where it is closed. One held by an object is closed by its
  `close()`, which `lifespan` in `server.py` calls.

## Growth

- A collection that outlives a request has a bound and an eviction.
- Every query that lists rows has a `LIMIT`, and every page a maximum.
- Every retry has a limit, or a growing wait with a ceiling.

## Transactions

- Every write is inside `store.transaction()`, and so is any read that decides it.
- No network call inside a transaction: writes are serialized across replicas, so a slow Linear
  would stall every writer.
- What the outside world is told (a span, a notification) happens after the commit, through
  `after_commit`.

## Evidence

- Every change of an operation's state records its run event with `record_event`, in the same
  transaction.
- Nothing updates or deletes rows of `run_events` or `past_proposals`.
- An event names who acted and on what, and carries no secret, and no more of what an agent wrote
  than the decision needs.

## Validation and errors

- Input is validated once, where it enters: the models in `models.py` or the route. A deeper check
  that repeats one, or that no input can reach, is noise.
- Each validation rule names a way input can go wrong, and a test refuses that input.
- No error message or log line quotes submitted input, a URL that holds a credential, or
  `str(exc)` of a library error.
- `except Exception` logs the type, and the decision after it is safe whatever the error.
