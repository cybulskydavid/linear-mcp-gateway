"""Searching Linear while it cannot be called, refuses the gateway's credential, or has its rate
limit reached: the agent is told so, and every call to Linear waits as an operation's would."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx2
import pytest

from proxy.core.errors import NotSentRateLimited
from proxy.core.service import ProxyService
from proxy.identity.persons import CallerIdentity
from proxy.integrations.linear.linear import LinearGraphQLAdapter
from proxy.interfaces.http_errors import error_response
from proxy.operations.create_linear_issue.models import CreateLinearIssueRequest
from proxy.operations.search_linear_issues import SearchLinearIssues
from proxy.operations.search_linear_issues.errors import NotSearched
from proxy.operations.search_linear_issues.models import SearchLinearIssuesRequest
from proxy.shared.errors import ProxyError
from support.gateway_helpers import (
    agent_client,
    approve_in_store,
    call_tool,
    gateway_app,
    gateway_service,
    gateway_settings,
    linear_settings,
    proposal_payload,
)
from support.simulated_linear import CLIENT_ID, CLIENT_SECRET, SimulatedLinear, refused_credential

TEAM = "00000000-0000-4000-8000-000000000001"
CALLER = CallerIdentity(user_id="agent")
REQUEST = SearchLinearIssuesRequest(run_id="run-a", query="checkout")

# What the agent is told, word for word, when Linear was not asked.
_AGENT_TOLD = {
    "unreachable": (
        "Linear cannot be called right now, so nothing was searched. Search again later."
    ),
    "credential": (
        "Linear refused the gateway's credential, so nothing was searched. Somebody has to fix "
        "the credential; searching again sooner does not help."
    ),
    "rate_limit": "Linear's rate limit is reached, so nothing was searched. Search again later.",
}


def _unreachable(request: httpx2.Request) -> httpx2.Response:
    """Linear's address refusing the connection, so the request never left."""
    raise httpx2.ConnectError("connection refused", request=request)


def _limiting(retry_after: str) -> Callable[[httpx2.Request], httpx2.Response]:
    """Linear's rate limiter refusing a request, asking for `retry_after` seconds."""
    errors = [{"message": "Rate limit exceeded", "extensions": {"code": "RATELIMITED"}}]
    return lambda request: httpx2.Response(
        429, headers={"Retry-After": retry_after}, json={"errors": errors}
    )


_LINEAR = {
    "unreachable": _unreachable,
    "credential": refused_credential,
    "rate_limit": _limiting("60"),
}


@contextmanager
def _searching(
    tmp_path: Path, linear: SimulatedLinear
) -> Iterator[tuple[ProxyService, SearchLinearIssues, list[datetime]]]:
    """The gateway's rules and its search, over the simulated team, both on one clock."""
    settings = gateway_settings(
        tmp_path,
        linear=linear_settings(team_id=TEAM, client_id=CLIENT_ID, client_secret=CLIENT_SECRET),
    )
    with ExitStack() as opened:
        adapter: LinearGraphQLAdapter = linear.adapter(TEAM)
        opened.callback(adapter.close)
        service = gateway_service(settings, adapter=adapter)
        opened.callback(service.store.close)
        search = SearchLinearIssues(adapter=adapter, store=service.store)
        now = [datetime.now(UTC)]
        search.clock = lambda: now[0]
        service.execution.clock = lambda: now[0]
        yield service, search, now


def _refused(search: SearchLinearIssues) -> str:
    """What the agent is told when the search is refused."""
    with pytest.raises(ProxyError) as refused:
        search.search_linear_issues(request=REQUEST, caller=CALLER)
    return str(refused.value)


@pytest.mark.parametrize("refusal", ["unreachable", "credential", "rate_limit"])
def test_the_agent_is_told_in_full_why_nothing_was_searched(tmp_path: Path, refusal: str) -> None:
    """Searches through the MCP tool while Linear cannot be called, refuses the gateway's
    credential, or has its rate limit reached.

    Checks the agent is told so word for word, and that nothing is recorded under its run.
    """
    settings = gateway_settings(
        tmp_path,
        linear=linear_settings(team_id=TEAM, client_id=CLIENT_ID, client_secret=CLIENT_SECRET),
    )
    with ExitStack() as opened:
        adapter = SimulatedLinear(answer=_LINEAR[refusal]).adapter(TEAM)
        opened.callback(adapter.close)
        client = opened.enter_context(
            agent_client(settings, app=gateway_app(settings, adapter=adapter))
        )
        run_id = call_tool(client, "read_policy", {})["run_id"]
        search = {"run_id": run_id, "query": "checkout"}
        refused = call_tool(client, "search_linear_issues", search, error=_AGENT_TOLD[refusal])
        events = client.get(f"/trace/{run_id}").json()["events"]

    shown = [block["text"] for block in refused["content"] if block["type"] == "text"]
    assert shown == [f"Error executing tool search_linear_issues: {_AGENT_TOLD[refusal]}"]
    assert [event["event_type"] for event in events] == ["policy.read"]


@pytest.mark.named_runs
def test_linears_rate_limit_holds_every_call_to_linear_until_it_ends(tmp_path: Path) -> None:
    """Searches while Linear's rate limit is reached and Linear asks for 30 seconds, searches
    again and has an approval carried out during them, then searches once they are over.

    Checks Linear is asked once during the wait, the approval waits too, and the search after the
    wait is answered.
    """
    linear = SimulatedLinear(answer=_limiting("30"))
    with _searching(tmp_path, linear) as (service, search, now):
        assert _refused(search) == _AGENT_TOLD["rate_limit"]
        held = service.store.backoff("linear")
        assert held.refusal == "rate_limited"
        assert held.retry_at == now[0] + timedelta(seconds=30)

        now[0] += timedelta(seconds=29)
        assert _refused(search) == _AGENT_TOLD["rate_limit"]
        approval_id = service.proposals.answer(
            request=CreateLinearIssueRequest(**proposal_payload(run_id="run-b")), caller=CALLER
        ).approval_request_id
        approve_in_store(service.store, approval_id)
        assert isinstance(service.execution.run_stored(approval_id), NotSentRateLimited)
        assert linear.requests == 1

        linear.answer = None
        now[0] += timedelta(seconds=1)
        assert search.search_linear_issues(request=REQUEST, caller=CALLER).issues == []
        assert linear.requests == 2  # the refused search and this one


@pytest.mark.named_runs
def test_a_refused_credential_holds_searches_and_is_counted_afresh_once_taken(
    tmp_path: Path,
) -> None:
    """Searches while Linear refuses the gateway's credential, again during the wait that caused,
    and once Linear takes the credential after it.

    Checks Linear is not asked during the wait, the refusal is counted once, and the search Linear
    answers starts the count of refusals afresh, as a creation Linear takes does.
    """
    linear = SimulatedLinear(answer=refused_credential)
    with _searching(tmp_path, linear) as (service, search, now):
        assert _refused(search) == _AGENT_TOLD["credential"]
        asked = linear.requests
        now[0] += timedelta(seconds=59)
        assert _refused(search) == _AGENT_TOLD["credential"]
        assert linear.requests == asked
        held = service.store.backoff("linear")
        assert held.refusal == "credential_refused" and held.credential_refusals == 1

        linear.answer = None
        now[0] += timedelta(seconds=1)
        assert search.search_linear_issues(request=REQUEST, caller=CALLER).issues == []
        assert service.store.backoff("linear").credential_refusals == 0


@pytest.mark.parametrize(
    ("refusal", "told"),
    [("rate_limited", "rate_limit"), ("credential_refused", "credential")],
)
@pytest.mark.named_runs
def test_a_hold_an_operation_met_keeps_the_search_from_linear(
    tmp_path: Path, refusal: str, told: str
) -> None:
    """Searches while Linear is held by a refusal an operation met.

    Checks the agent is told why, and Linear is not asked.
    """
    linear = SimulatedLinear()
    with _searching(tmp_path, linear) as (service, search, now):
        service.store.hold("linear", refusal, until=now[0] + timedelta(seconds=300), now=now[0])
        assert _refused(search) == _AGENT_TOLD[told]
    assert linear.requests == 0


@pytest.mark.named_runs
def test_linear_out_of_reach_holds_nothing(tmp_path: Path) -> None:
    """Searches twice while Linear's address refuses the connection.

    Checks each search asks Linear and is refused, and that nothing holds Linear afterwards, as for
    an operation that could not be sent.
    """
    linear = SimulatedLinear(answer=_unreachable)
    with _searching(tmp_path, linear) as (service, search, _):
        for _ in range(2):
            assert _refused(search) == _AGENT_TOLD["unreachable"]
        assert service.store.backoff("linear").refusal is None
    assert linear.requests == 2  # one for each search


def test_a_search_not_made_has_a_status_of_its_own_over_http() -> None:
    """Renders the refusal of a search as the HTTP boundary renders every governance failure.

    Checks it is a 503 with the agent's text and no challenge, not a failure re-raised as a 500:
    the REST routes do not search, but no governance failure is left without a status.
    """
    answer = error_response(NotSearched("Linear"), challenge=lambda error: "unused")
    assert answer.status_code == 503
    assert answer.body == b'{"detail":"' + _AGENT_TOLD["unreachable"].encode() + b'"}'
    assert "WWW-Authenticate" not in answer.headers
