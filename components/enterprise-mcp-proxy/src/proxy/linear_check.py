"""Check a real Linear team against what the gateway relies on, by creating one issue in it.

Linear documents that a creation may carry its own issue id, and not what a second creation with
the same id does, nor whether it stores a description exactly as sent. The gateway's reconciliation
depends on the first answer, and shows operators the second. Run this against a test team before
relying on the gateway there. It reads `LINEAR_TEAM_ID` and the gateway's Linear credential, and
nothing else.

Every finding is confirmed, a mismatch, or unresolved. Unresolved means Linear gave no answer to
the question, because it could not be reached or failed for another reason, and proves nothing.
"""

from __future__ import annotations

import argparse
import re
import sys
import uuid
from enum import IntEnum

import httpx2
from pydantic import ValidationError

from proxy.integrations.linear.errors import (
    LinearIssueIdMismatch,
    LinearIssueNotFound,
    LinearRefusedCredential,
)
from proxy.integrations.linear.linear import LinearGraphQLAdapter
from proxy.integrations.linear.linear_config import LinearSettings
from proxy.integrations.linear.linear_responses import graphql_error_extension, graphql_errors
from proxy.integrations.linear.models import AdapterIssue
from proxy.integrations.linear.operation_identity import operation_description, same_description

# Markdown an agent commonly writes, in forms an editor might rewrite when it stores them.
SAMPLE_DESCRIPTION = """Checkout fails for **some** customers after 4.2.0.

- first seen: `2026-01-01T10:00Z`
* error rate: 12%

1. open the dashboard
2. compare <before> & after

https://status.example.com/incidents/1"""

# The `extensions.type` Linear's own SDK reads as a mutation failed by its input.
_INVALID_INPUT = "invalid input"
# How an error says that an id is taken. Linear documents no code for it, so a refusal worded in
# another way stays unresolved, and the report shows its message for a person to judge.
_TAKEN = re.compile(
    r"\b(already (exists?|in use|taken|used)|duplicate|conflict|must be unique|not unique)", re.I
)
_NAMES_AN_ID = re.compile(r"\b(this|the same|given|provided) (id|identifier|uuid)\b", re.I)
# Linear's own wording, seen on a real team on 2026-12-06: it names no id, only that inserting an
# issue conflicted. Creating an issue inserts nothing else that could conflict.
_ISSUE_INSERT_CONFLICT = re.compile(r"^conflict on insert of Issue$", re.I)


class Verdict(IntEnum):
    """What a finding says, and the command's exit status for it.

    2 is left to argparse, which exits with it when the command is used wrongly.
    """

    confirmed = 0
    unresolved = 3
    mismatch = 1


# The whole check says what its gravest finding says.
_PRECEDENCE = (Verdict.mismatch, Verdict.unresolved, Verdict.confirmed)
_CONCLUSIONS = {
    Verdict.confirmed: "The gateway can rely on this team.",
    Verdict.mismatch: "Do not rely on this team: it does not do what the gateway needs.",
    Verdict.unresolved: "Not established: see what is unresolved above, and run the check again.",
}


def _adapter() -> LinearGraphQLAdapter:
    linear = LinearSettings()
    return LinearGraphQLAdapter(
        linear.team_id, client_id=linear.client_id, client_secret=linear.client_secret
    )


def _refused_the_input(error: Exception) -> bool:
    """Whether Linear read the request and refused what it said, rather than failing otherwise."""
    errors = graphql_errors(error)
    return bool(errors) and all(
        graphql_error_extension(error, "type") == _INVALID_INPUT for error in errors
    )


def _refused_the_id(error: Exception, issue_id: str) -> bool:
    """Whether Linear refused the creation because that issue id is taken, and for nothing else.

    A refused input alone does not say so: the same request can be refused for its priority, say,
    if the team's settings changed in between.
    """
    messages = [str(e.get("message")) for e in graphql_errors(error)]
    return _refused_the_input(error) and all(
        _ISSUE_INSERT_CONFLICT.search(text.strip())
        or (_TAKEN.search(text) and (issue_id in text or _NAMES_AN_ID.search(text)))
        for text in messages
    )


def _failure(error: Exception) -> str:
    """What went wrong. Never the request, which carried the credential."""
    text = type(error).__name__
    if isinstance(error, LinearRefusedCredential):
        return "Linear refused the credential"
    if isinstance(error, httpx2.HTTPStatusError):
        text = f"HTTP {error.response.status_code}"
    for e in graphql_errors(error)[:1]:
        text += f", type {graphql_error_extension(e, 'type')!r}, message {e.get('message')!r}"
    return "".join(c if c.isprintable() else "?" for c in text)[:300]


def check(adapter: LinearGraphQLAdapter) -> Verdict:  # noqa: C901, PLR0912, PLR0915 - one check, step by step, in order
    """Create one issue, look it up, create it again, and report what was established."""
    key = uuid.uuid4().hex
    title = f"Gateway check {key[:8]}, safe to delete"
    issue_id = str(uuid.uuid4())
    verdicts: list[Verdict] = []

    def create() -> AdapterIssue:
        return adapter.create_issue(
            title=title,
            description=SAMPLE_DESCRIPTION,
            priority=4,
            issue_id=issue_id,
            idempotency_key=key,
        )

    def report(verdict: Verdict, text: str) -> None:
        verdicts.append(verdict)
        print(f"{verdict.name.upper():11}{text}")

    def compare(holds: bool, text: str) -> None:
        report(Verdict.confirmed if holds else Verdict.mismatch, text)

    def unanswered(question: str, error: Exception) -> None:
        if isinstance(error, LinearIssueIdMismatch):
            report(Verdict.mismatch, f"{question}: {error}")
            return
        verdict = Verdict.mismatch if _refused_the_input(error) else Verdict.unresolved
        report(verdict, f"{question}: {_failure(error)}")

    def overall() -> Verdict:
        return next(verdict for verdict in _PRECEDENCE if verdict in verdicts)

    try:
        adapter.ensure_ready()
        created = create()
    except Exception as error:  # noqa: BLE001 - any failure is a finding of the check
        unanswered("an issue can be created with an id of its own", error)
        return overall()
    report(Verdict.confirmed, f"created {created.issue_id} with an id of its own: {created.url}")

    try:
        found = adapter.get_issue(issue_id)
    except Exception as error:  # noqa: BLE001 - any failure is a finding of the check
        unanswered("the issue can be looked up by that id", error)
    else:
        compare(found.issue_id == created.issue_id, "the id finds that issue")
        compare(found.uuid == issue_id, "Linear kept the id the gateway gave it")
        # Reconciliation recognises an issue by its id and only shows what differs, so this says
        # what operators will see on every issue, and not whether the gateway can be relied on.
        expected = operation_description(SAMPLE_DESCRIPTION, key)
        if (found.title, found.priority) != (title, 4) or not same_description(
            found.description, expected
        ):
            print("NOTE       Linear changed what it was sent beyond its markdown formatting;")
            print("           reconciling an issue will list that as a difference.")
            print(f"           sent:   {expected!r}\n           stored: {found.description!r}")

    # Settling a lost answer against an issue with another id needs Linear's word that there is none
    # with the operation's own.
    missing = "Linear says when it has no issue with an id"
    try:
        stray = adapter.get_issue(str(uuid.uuid4()))
    except LinearIssueNotFound:
        report(Verdict.confirmed, missing)
    except Exception as error:  # noqa: BLE001 - any failure is a finding of the check
        report(Verdict.unresolved, f"{missing}: the gateway does not know {_failure(error)}")
    else:
        report(Verdict.mismatch, f"{missing}: a made-up id found {stray.issue_id}")

    # The same request, byte for byte. Only the first issue coming back, or a refusal that says the
    # id is taken, shows how Linear treats the id.
    second = "a second creation with that id"
    try:
        again = create()
    except Exception as error:  # noqa: BLE001 - any failure is a finding of the check
        if _refused_the_id(error, issue_id):
            report(Verdict.confirmed, f"{second} is refused: {_failure(error)}")
        elif isinstance(error, LinearIssueIdMismatch):
            report(Verdict.mismatch, f"{second}: {error}")
        else:
            report(
                Verdict.unresolved,
                f"what {second} does: Linear did not say. The attempt ended with {_failure(error)}",
            )
    else:
        same = again.issue_id == created.issue_id
        which = "the first" if same else "another"
        compare(same, f"{second} returns {which} issue: {again.issue_id}")

    try:
        matching = len(adapter.search_issues(query=title, limit=20))
    except Exception as error:  # noqa: BLE001 - any failure is a finding of the check
        report(Verdict.unresolved, f"how many such issues the team has: {_failure(error)}")
    else:
        # None found contradicts the creation above, so it says the search lags, not that all is
        # well.
        count = {0: Verdict.unresolved, 1: Verdict.confirmed}.get(matching, Verdict.mismatch)
        report(count, f"after both creations a search finds {matching} such issue(s)")
    return overall()


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--create-test-issue",
        action="store_true",
        required=True,
        help="confirm that an issue may be created in the team LINEAR_TEAM_ID names",
    )
    parser.parse_args()
    try:
        adapter = _adapter()
    except ValidationError as error:
        parser.error("; ".join(str(detail["msg"]) for detail in error.errors()))
    try:
        verdict = check(adapter)
    finally:
        adapter.close()
    print(_CONCLUSIONS[verdict])
    sys.exit(verdict)


if __name__ == "__main__":
    main()
