"""The check an operator runs against a real Linear team, here against imagined ones."""

from __future__ import annotations

import sys

import httpx2
import pytest
from pydantic import ValidationError

from proxy import linear_check
from proxy.integrations.linear.linear import LinearGraphQLAdapter
from proxy.integrations.linear.linear_config import LinearSettings
from proxy.linear_check import Verdict
from support.simulated_linear import (
    Answer,
    SimulatedLinear,
    graphql_data,
    graphql_error,
    linear_markdown,
)

TEAM = "00000000-0000-4000-8000-000000000001"


def _lost(error: type[httpx2.TransportError]) -> Answer:
    def fail(request: httpx2.Request) -> httpx2.Response:
        raise error("no answer", request=request)

    return fail


def _adapter(linear: SimulatedLinear | Answer) -> LinearGraphQLAdapter:
    """The adapter connected to this team, or to one answering every GraphQL request this way."""
    team = linear if isinstance(linear, SimulatedLinear) else SimulatedLinear(answer=linear)
    return team.adapter(TEAM)


@pytest.mark.parametrize(
    "second,said",
    [
        ("returned", "returns the first issue: TEST-1"),
        ("refused", "is refused: LinearGraphQLResponseError, type 'invalid input'"),
        (
            graphql_error(200, "invalid input", "An issue with this id already exists"),
            "with that id is refused",
        ),
        (
            graphql_error(400, "invalid input", "Duplicate key value: {id}"),
            "with that id is refused",
        ),
    ],
    ids=["first-issue-returned", "refused-as-linear-did", "id-already-exists", "duplicate-of-id"],
)
def test_a_team_that_keeps_one_issue_per_id_is_confirmed(
    capsys: pytest.CaptureFixture[str], second: Answer | str, said: str
) -> None:
    """Checks a team that answers a second creation with the first issue, and ones that refuse it
    because the id is taken, in the words a real team used and in others. Each is confirmed, and
    the report says which it was."""
    linear = SimulatedLinear(second=second)
    assert linear_check.check(_adapter(linear)) is Verdict.confirmed
    assert len(linear.issues) == 1
    assert said in capsys.readouterr().out


@pytest.mark.parametrize(
    "second",
    [
        _lost(httpx2.ConnectError),
        _lost(httpx2.ReadTimeout),
        graphql_error(401, "authentication error"),
        graphql_error(403, "forbidden"),
        graphql_error(429, "ratelimited"),
        graphql_error(500, "internal error"),
        graphql_error(500, "invalid input", "An issue with this id already exists"),
        graphql_error(200, "internal error", "An issue with this id already exists"),
        graphql_error(400, "invalid input"),
        graphql_error(400, "invalid input", "Priority 4 is not allowed in this team"),
        graphql_error(400, "invalid input", "The team id is not valid"),
        graphql_error(400, "invalid input", "Labels conflict with each other"),
        graphql_error(400, "invalid input", "conflict on insert of IssueLabel"),
        graphql_error(500, "internal error", "conflict on insert of Issue"),
        graphql_error(400, "invalid input", "An issue with this title already exists"),
        graphql_error(
            400, "invalid input", "An issue with this id already exists", "Priority is not allowed"
        ),
        graphql_error(200, "usage limit exceeded"),
        lambda request: httpx2.Response(
            400,
            json={"errors": [{"message": "This ID already exists", "extensions": "invalid input"}]},
        ),
        lambda request: httpx2.Response(400, text="not JSON"),
        lambda request: httpx2.Response(200, json={"data": {"issueCreate": {"success": False}}}),
    ],
    ids=[
        "never-connected",
        "timed-out",
        "unauthenticated",
        "forbidden",
        "rate-limited",
        "server-error",
        "server-error-naming-the-id",
        "internal-error-naming-the-id",
        "input-refused-unexplained",
        "input-refused-for-its-priority",
        "input-refused-for-another-id",
        "input-refused-for-another-conflict",
        "input-refused-for-another-insert",
        "internal-error-on-insert",
        "input-refused-for-its-title",
        "input-refused-for-two-reasons",
        "usage-limit",
        "non-object-extensions",
        "unreadable-400",
        "unexplained-failure",
    ],
)
def test_a_second_creation_linear_did_not_answer_is_unresolved(
    capsys: pytest.CaptureFixture[str], second: Answer
) -> None:
    """Creates the issue, fails the second creation for a reason that has nothing to do with the
    id, and finds one issue afterwards.

    Checks that single issue is not taken as proof: the result is unresolved, and the report says
    what was not established.
    """
    linear = SimulatedLinear(second=second)

    assert linear_check.check(_adapter(linear)) is Verdict.unresolved
    output = capsys.readouterr().out
    assert len(linear.issues) == 1 and "a search finds 1 such issue(s)" in output
    assert "UNRESOLVED what a second creation with that id does" in output


@pytest.mark.parametrize(
    "linear,reason",
    [
        (SimulatedLinear(second="created"), "a search finds 2 such issue(s)"),
        (SimulatedLinear(second="created", search="first"), "returns another issue: TEST-2"),
        (SimulatedLinear(keeps_ids=False), "MISMATCH   Linear kept the id"),
        # What is known to be wrong outweighs what is not known.
        (
            SimulatedLinear(second=_lost(httpx2.ReadTimeout), keeps_ids=False),
            "MISMATCH   Linear kept the id",
        ),
    ],
    ids=["second-issue", "unsearchable-yet", "id-not-kept", "id-not-kept-and-unresolved"],
)
def test_a_team_the_gateway_cannot_rely_on_is_a_mismatch(
    capsys: pytest.CaptureFixture[str], linear: SimulatedLinear, reason: str
) -> None:
    """Checks a team that creates a second issue under the same id, and one that answers with an id
    other than the one sent. The first could duplicate issues; in the second, the gateway could not
    recognise its own."""
    assert linear_check.check(_adapter(linear)) is Verdict.mismatch
    assert reason in capsys.readouterr().out


def test_a_different_uuid_in_the_creation_response_is_a_mismatch(capsys):
    """Stops the diagnostic before sending another create when its result has the wrong UUID."""
    linear = SimulatedLinear()

    def wrong_uuid(request):
        result = linear.handle(request).json()
        result["data"]["issueCreate"]["issue"]["id"] = "00000000-0000-4000-8000-0000000000ff"
        return httpx2.Response(200, json=result)

    assert linear_check.check(_adapter(wrong_uuid)) is Verdict.mismatch
    assert "Linear returned a different issue UUID" in capsys.readouterr().out
    assert len(linear.issues) == 1


def test_a_description_linear_only_reformatted_is_not_noted(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Has the team store the description with the markdown formatting a real Linear team gave it.
    The result is confirmed, and no difference is reported."""
    linear = SimulatedLinear(stores=linear_markdown)
    assert linear_check.check(_adapter(linear)) is Verdict.confirmed
    assert "NOTE" not in capsys.readouterr().out


def test_a_description_stored_otherwise_is_noted_and_not_held_against_the_team(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Checks a team whose editor changes the words of descriptions. Reconciliation recognises an
    issue by its id, so the result is confirmed, and the report says what operators will see."""
    linear = SimulatedLinear(stores=lambda text: text.replace("error rate", "failure rate"))
    assert linear_check.check(_adapter(linear)) is Verdict.confirmed
    assert "will list that as a difference" in capsys.readouterr().out


@pytest.mark.parametrize(
    "search",
    [_lost(httpx2.ReadTimeout), lambda request: graphql_data({"issues": {"nodes": []}})],
    ids=["search-fails", "search-finds-nothing"],
)
def test_issues_that_cannot_be_counted_are_unresolved(search: Answer) -> None:
    """Has the search fail, and find nothing although an issue was just created. Neither shows that
    the team holds a single issue."""
    assert linear_check.check(_adapter(SimulatedLinear(search=search))) is Verdict.unresolved


def test_a_missing_issue_reported_in_other_words_is_unresolved(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Checks a team that answers a lookup of an issue it does not have in words the gateway does
    not know. The gateway would take that for a failed lookup, so the report shows the words."""
    linear = SimulatedLinear(missing="No such thing here")
    assert linear_check.check(_adapter(linear)) is Verdict.unresolved
    assert "No such thing here" in capsys.readouterr().out


def test_a_refused_credential_is_reported_without_it(capsys: pytest.CaptureFixture[str]) -> None:
    """Has Linear refuse the key and quote it back. Checks the report holds the status only, and
    that nothing is claimed about the team."""
    adapter = _adapter(lambda request: httpx2.Response(401, text="echoed-test-credential"))

    assert linear_check.check(adapter) is Verdict.unresolved
    output = capsys.readouterr().out
    assert "Linear refused the credential" in output and "echoed-test-credential" not in output


@pytest.mark.parametrize(
    "second,status,conclusion",
    [
        ("returned", 0, "can rely on this team"),
        ("created", 1, "Do not rely on this team"),
        (_lost(httpx2.ConnectError), 3, "Not established"),
    ],
    ids=["confirmed", "mismatch", "unresolved"],
)
def test_the_exit_status_tells_the_three_results_apart(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    second: Answer | str,
    status: int,
    conclusion: str,
) -> None:
    """Runs the command against a team of each kind, and checks its exit status and last line."""
    monkeypatch.setenv("LINEAR_TEAM_ID", TEAM)
    monkeypatch.setattr(sys, "argv", ["linear_check", "--create-test-issue"])
    monkeypatch.setattr(linear_check, "_adapter", lambda: _adapter(SimulatedLinear(second=second)))

    with pytest.raises(SystemExit) as ended:
        linear_check.main()

    assert ended.value.code == status
    assert conclusion in capsys.readouterr().out.splitlines()[-1]


def test_nothing_is_created_without_the_explicit_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Runs the command without its confirmation, and checks it stops before building a client."""
    monkeypatch.setattr(sys, "argv", ["linear_check"])
    monkeypatch.setattr(linear_check, "_adapter", lambda: pytest.fail("reached Linear"))
    with pytest.raises(SystemExit) as stopped:
        linear_check.main()
    assert stopped.value.code == 2


@pytest.mark.parametrize(
    "name,value",
    [
        ("LINEAR_TEAM_ID", "invalid-team"),
        ("LINEAR_TEAM_ID", "AAAAAAAA-0000-4000-8000-000000000001"),
        ("LINEAR_CLIENT_ID", " "),
        ("LINEAR_CLIENT_SECRET", ""),
    ],
)
def test_gateway_and_linear_check_reject_the_same_invalid_connection(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    value: str,
) -> None:
    """Sets one Linear variable to something invalid and reads the settings as the gateway does,
    then runs the check with the same environment.

    Checks both refuse it with the same message before any request reaches Linear, and the check
    exits as a usage error.
    """
    monkeypatch.setenv("LINEAR_TEAM_ID", TEAM)
    monkeypatch.setenv("LINEAR_CLIENT_ID", "app")
    monkeypatch.setenv("LINEAR_CLIENT_SECRET", "app-secret")
    monkeypatch.setenv(name, value)
    monkeypatch.setattr(sys, "argv", ["linear_check", "--create-test-issue"])
    monkeypatch.setattr(httpx2, "Client", lambda *args, **kwargs: pytest.fail("reached Linear"))

    with pytest.raises(ValidationError, match=name) as invalid:
        LinearSettings()
    with pytest.raises(SystemExit) as stopped:
        linear_check.main()
    assert stopped.value.code == 2
    assert str(invalid.value.errors()[0]["ctx"]["error"]) in capsys.readouterr().err
