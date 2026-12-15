"""The tool-call budget each caller has, shared by every replica."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from proxy.core.errors import RateLimited
from proxy.core.policy import POLICY_URI
from proxy.core.rate_limit import ToolCallLimiter
from proxy.settings import ProxySettings
from support.gateway_helpers import (
    agent_client,
    call_tool,
    change_state,
    gateway_settings,
    gateway_store,
    read_state,
    rpc,
)


def _age_budget(settings: ProxySettings, caller_id: str, seconds: int) -> None:
    """Moves a caller's last spend that many seconds back in time, or ahead of it if negative."""
    changed = change_state(
        settings,
        "UPDATE tool_call_budgets SET updated_at = updated_at - make_interval(secs => :seconds) "
        "WHERE caller_id = :caller",
        seconds=seconds,
        caller=caller_id,
    )
    assert changed == 1


def test_tool_call_budget_is_a_token_bucket_per_caller(tmp_path: Path) -> None:
    """Checks a caller may spend its whole budget at once, is then told how long to wait, and is
    allowed again once that much time has passed; another caller's budget is untouched.

    Time passes in the database, which is the only clock the budget has: the test sets the
    budget's last spend back.
    """
    settings = gateway_settings(tmp_path)
    store = gateway_store(settings)
    limiter = ToolCallLimiter(store, per_minute=3)
    try:
        for _ in range(3):
            limiter.acquire("agent")
        with pytest.raises(RateLimited) as refused:
            limiter.acquire("agent")
        assert refused.value.retry_after_seconds == 20

        limiter.acquire("someone-else")
        _age_budget(settings, "agent", 19)
        with pytest.raises(RateLimited):
            limiter.acquire("agent")
        _age_budget(settings, "agent", 1)
        limiter.acquire("agent")
    finally:
        store.close()


def test_a_budget_last_spent_ahead_of_the_database_waits_until_it_refills(tmp_path: Path) -> None:
    """Spends a caller's whole budget of three, sets its last spend a minute ahead of the
    database's time, as a replica whose clock was early left it, and spends again.

    Checks the call is refused and told to wait the minute until the budget starts to refill
    and the twenty seconds the refill then takes, not the twenty seconds alone.
    """
    settings = gateway_settings(tmp_path)
    store = gateway_store(settings)
    limiter = ToolCallLimiter(store, per_minute=3)
    try:
        for _ in range(3):
            limiter.acquire("agent")
        _age_budget(settings, "agent", -60)
        with pytest.raises(RateLimited) as refused:
            limiter.acquire("agent")
        assert refused.value.retry_after_seconds == 80
    finally:
        store.close()


def test_two_replicas_spend_from_one_budget(tmp_path: Path) -> None:
    """Gives two limiters, as two replicas would have, their own store over one database, and
    checks the calls one of them allows are gone from the other's budget, and that the budget
    refuses both once it is spent."""
    settings = gateway_settings(tmp_path)
    first, second = gateway_store(settings), gateway_store(settings)
    try:
        ToolCallLimiter(first, per_minute=2).acquire("agent")
        ToolCallLimiter(second, per_minute=2).acquire("agent")
        with pytest.raises(RateLimited):
            ToolCallLimiter(first, per_minute=2).acquire("agent")
        with pytest.raises(RateLimited):
            ToolCallLimiter(second, per_minute=2).acquire("agent")
    finally:
        first.close()
        second.close()


@pytest.mark.named_runs
def test_a_tool_call_over_budget_is_refused_before_it_does_any_work(tmp_path: Path) -> None:
    """Gives the agent a budget of two calls and makes a third.

    Checks the third is a tool error naming the wait, and that it left no audit event behind:
    the handler never ran. An unknown tool name spends the budget like any other call.
    """
    settings = gateway_settings(tmp_path, tool_calls_per_minute=2)
    with agent_client(settings) as client:
        call_tool(client, "read_policy", {"run_id": "run-budget"})
        call_tool(client, "no_such_tool", {}, error="Unknown tool")
        refused = call_tool(
            client, "read_policy", {"run_id": "run-budget"}, error="rate limit exceeded"
        )
        assert "Retry in" in json.dumps(refused)

        trail = client.get("/trace/run-budget").json()
        assert [event["event_type"] for event in trail["events"]] == ["policy.read"]


def test_a_resource_read_spends_the_callers_budget(tmp_path: Path) -> None:
    """Gives the agent a budget of two calls, reads the policy resource and a resource that does
    not exist, then calls a tool and reads the policy again.

    Checks the reads spent the budget: the tool call is refused, and so is the read after it, with
    the wait. Only the first read is in the audit trail, under the one run it started.
    """
    settings = gateway_settings(tmp_path, tool_calls_per_minute=2)
    with agent_client(settings) as client:
        rpc(client, "resources/read", {"uri": POLICY_URI})
        rpc(
            client,
            "resources/read",
            {"uri": "support://no-such-resource"},
            error="Unknown resource",
        )
        call_tool(client, "read_policy", {}, error="rate limit exceeded")
        refused = rpc(client, "resources/read", {"uri": POLICY_URI}, error="rate limit exceeded")
    assert "Retry in" in refused["message"]

    assert read_state(settings, "SELECT event_type FROM run_events") == [("policy.read",)]
    assert read_state(settings, "SELECT count(*) FROM runs") == [(1,)]
