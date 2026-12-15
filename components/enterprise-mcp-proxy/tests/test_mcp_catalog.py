"""What the gateway offers MCP clients, and how it refuses a bad request."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from mcp.types import INVALID_PARAMS

from proxy.core.policy import load_policy
from proxy.interfaces.mcp.caller import RUN_ID_META_KEY
from proxy.interfaces.mcp.pause import APPROVAL_ID_META_KEY
from proxy.shared.validation import READABLE_TEXT
from support.gateway_helpers import (
    AGENT_ID,
    REFUSED_CREDENTIALS,
    bearer,
    call_tool,
    catalog_server,
    challenge,
    correlation,
    gateway_settings,
    gateway_store,
    raw_rpc,
    rpc,
)


def test_mcp_resources_list_returns_policy_resource(tmp_path: Path) -> None:
    """Lists the server's resources and checks the ticket routing policy URI is present."""
    resources = asyncio.run(catalog_server(tmp_path).list_resources())
    uris = {r.uri for r in resources}

    assert "support://policies/ticket_routing.md" in uris


@pytest.mark.named_runs
def test_mcp_resource_read_returns_policy_content(client: TestClient) -> None:
    """Reads the policy as a resource and as a tool and checks both return identical content.

    Also checks the resource read records a single `policy.read` event attributed to the agent.
    """
    contents = rpc(
        client,
        "resources/read",
        {
            "uri": "support://policies/ticket_routing.md",
            **correlation("run-resource"),
        },
    )["contents"]
    policy = call_tool(client, "read_policy", {"run_id": "run-tool"})
    assert contents[0]["text"] == policy["content"]
    assert "approval" in policy["content"].lower()
    events = client.get("/trace/run-resource").json()["events"]
    assert [event["event_type"] for event in events] == ["policy.read"]
    assert events[0]["caller_id"] == AGENT_ID


@pytest.mark.parametrize("credential", sorted(REFUSED_CREDENTIALS))
def test_resource_rejects_unauthenticated_reads(
    client: TestClient,
    credential: str,
    tmp_path: Path,
) -> None:
    """Reads the policy resource with no credential, and with each kind the gateway must refuse.

    Each must answer 401 with the appropriate `WWW-Authenticate` challenge, return none of the
    policy text, and leave no audit event behind.
    """
    token = REFUSED_CREDENTIALS[credential]()
    del client.headers["Authorization"]
    if token is not None:
        client.headers.update(bearer(token))
    response = raw_rpc(
        client,
        "resources/read",
        {"uri": "support://policies/ticket_routing.md", **correlation("run-denied")},
    )
    assert response.status_code == 401
    # A first contact is told how to authenticate; a rejected credential is told it was the token.
    expected = challenge() if token is None else challenge("invalid_token")
    assert response.headers["WWW-Authenticate"] == expected
    assert "Ticket routing policy" not in response.text
    store = gateway_store(gateway_settings(tmp_path))
    assert store.list_events_for_run("run-denied") == []


def test_tool_schemas_expose_constraints_and_annotations(client: TestClient) -> None:
    """Validates the advertised input schemas with a JSON Schema validator.

    Checks the run id constraint and that a policy read may start a run without one, the search
    limit bounds, the priority and title limits, that the query, the title and the description
    say what readable text is, that a creation must name its source case, that a client-supplied
    approver id is rejected, that the `ctx` parameter is hidden, and that the read-only,
    destructive and idempotent hints match each tool.
    """
    tools = {tool["name"]: tool for tool in rpc(client, "tools/list", {})["tools"]}
    policy = tools["read_policy"]["inputSchema"]
    valid = {"run_id": "run-schema"}
    assert Draft202012Validator(policy).is_valid({})
    assert Draft202012Validator(policy).is_valid(valid)
    assert not Draft202012Validator(policy).is_valid({**valid, "run_id": "../invalid"})
    search = tools["search_linear_issues"]["inputSchema"]
    assert search["properties"]["limit"]["minimum"] == 1
    assert search["properties"]["limit"]["maximum"] == 20
    assert search["properties"]["query"]["description"] == READABLE_TEXT
    creation = tools["create_linear_issue"]["inputSchema"]
    assert creation["properties"]["priority"]["enum"] == ["urgent", "high", "medium", "low"]
    assert creation["properties"]["title"]["maxLength"] == 140
    assert creation["properties"]["title"]["description"] == f"One line. {READABLE_TEXT}"
    assert creation["properties"]["description"]["description"] == READABLE_TEXT
    # At-most-once holds per operation key, so the caller is not offered one to choose.
    assert "idempotency_key" not in creation["properties"]
    proposal = {
        **valid,
        "title": "Incident title",
        "description": "Incident details",
        "priority": "urgent",
        "source": {"system": "sentry", "case_id": "PAY-123"},
    }
    validator = Draft202012Validator(creation)
    assert validator.is_valid(proposal)
    assert not validator.is_valid({k: v for k, v in proposal.items() if k != "source"})
    # A model chooses a priority by name, never by Linear's number, which reads backwards.
    assert not validator.is_valid({**proposal, "priority": 1})
    assert not validator.is_valid({**proposal, "approval": {"approver_id": "manager"}})
    for name, tool in tools.items():
        assert "ctx" not in tool["inputSchema"]["properties"]
        assert tool["annotations"]["readOnlyHint"] == (name != "create_linear_issue")
        assert tool["annotations"]["destructiveHint"] is False
    assert tools["create_linear_issue"]["annotations"]["idempotentHint"] is False


def test_catalog_conforms_to_the_targeted_protocol_revision(client: TestClient) -> None:
    """Asserts the protocol obligations of `2026-07-28` that a dependency bump could silently drop.

    Covers the output schema on every tool, a stable `tools/list` order, correlation keys outside
    the reserved namespace, and the error code for a resource the server does not have.

    `ttlMs` and `cacheScope` are not asserted here. This client negotiates `2025-06-18`, and the
    SDK serializes per negotiated revision, so fields the modern era introduced are correctly
    absent. They belong with the modern-era host tests, and only once the proxy sets them itself.
    """
    first = rpc(client, "tools/list", {})
    second = rpc(client, "tools/list", {})

    # Bidirectional or half a contract: a caller can validate what comes back, not only what goes.
    for tool in first["tools"]:
        assert tool["outputSchema"], f"{tool['name']} advertises no output schema"

    # SHOULD in this revision, and what makes the catalog cacheable at all.
    assert [tool["name"] for tool in first["tools"]] == [tool["name"] for tool in second["tools"]]

    # `io.modelcontextprotocol/*` belongs to the specification; correlation uses our own prefix.
    for key in (RUN_ID_META_KEY, APPROVAL_ID_META_KEY):
        assert not key.startswith("io.modelcontextprotocol/")

    # `2026-07-28` moved resource-not-found onto invalid params, not a server failure.
    refusal = rpc(
        client,
        "resources/read",
        {"uri": "support://policies/platform/ticket_routing.md"},
        error="Unknown resource",
    )
    assert refusal["code"] == -32602


@pytest.mark.parametrize(
    "name,arguments",
    [
        ("read_policy", {"run_id": "../private-input-marker"}),
        (
            "search_linear_issues",
            {
                "run_id": "run-invalid",
                "query": "private-input-marker",
                "limit": 21,
            },
        ),
        (
            "create_linear_issue",
            {
                "run_id": "run-invalid",
                "title": "Valid title",
                "description": "private-input-marker",
                "priority": 1,
            },
        ),
    ],
)
def test_invalid_tool_arguments_are_redacted(
    client: TestClient,
    name: str,
    arguments: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Calls each tool with one out-of-range argument that also carries a marker string.

    Checks the call fails with `Invalid arguments` before any service method runs, and that the
    marker appears in neither the response nor the logs.
    """
    with (
        patch("proxy.core.service.ProxyService.read_policy") as read_policy,
        patch(
            "proxy.operations.search_linear_issues.SearchLinearIssues.search_linear_issues"
        ) as search,
        patch("proxy.core.proposals.ProposalIntake.answer_or_prepare") as create,
    ):
        result = call_tool(client, name, arguments, error="Invalid arguments")
        read_policy.assert_not_called()
        search.assert_not_called()
        create.assert_not_called()
    assert "private-input-marker" not in json.dumps(result) + caplog.text


@pytest.mark.parametrize("resource", [False, True])
def test_unexpected_errors_are_redacted_and_correlated(
    client: TestClient,
    resource: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Makes the policy service raise an exception with a marker message, through both the tool
    and the resource path.

    Checks the caller sees only `Operation failed` with a 32-hex reference, the marker is in neither
    the response nor the logs, and the same reference and the exception type are logged.
    """
    with patch(
        "proxy.core.service.ProxyService.read_policy",
        side_effect=RuntimeError("private-error-marker"),
    ):
        if resource:
            result = rpc(
                client,
                "resources/read",
                {"uri": "support://policies/ticket_routing.md"},
                error="Operation failed",
            )
        else:
            result = call_tool(
                client,
                "read_policy",
                {"run_id": "run-error"},
                error="Operation failed",
            )
    assert "private-error-marker" not in json.dumps(result) + caplog.text
    reference = re.search(r"reference ([a-f0-9]{32})", json.dumps(result))
    assert reference is not None
    assert reference.group(1) in caplog.text
    assert "RuntimeError" in caplog.text


def test_tools_advertise_constrained_output_schemas(tmp_path: Path) -> None:
    """Checks every tool declares an output schema with named properties that does not allow
    arbitrary additional properties."""
    tools = asyncio.run(catalog_server(tmp_path).list_tools())

    for tool in tools:
        schema = tool.output_schema
        assert schema is not None, tool.name
        # An unconstrained object schema advertises nothing; the contract must be real.
        assert schema.get("properties"), tool.name
        assert schema.get("additionalProperties") is not True, tool.name


def test_create_linear_issue_publishes_its_answers_by_name(client: TestClient) -> None:
    """Reads the output schema `create_linear_issue` advertises in `tools/list`.

    Checks its answers are the five models clients know, by their names and in their order, and
    that an existing case carries its issue as `LinearIssue`: a generic answer advertised as itself
    would be named after its parameter instead.
    """
    tools = {tool["name"]: tool for tool in rpc(client, "tools/list", {})["tools"]}
    schema = tools["create_linear_issue"]["outputSchema"]

    answers = [variant["$ref"] for variant in schema["properties"]["result"]["anyOf"]]
    assert answers == [
        f"#/$defs/{name}"
        for name in (
            "InputRequiredResponse",
            "ApprovedResponse",
            "CreateLinearIssueSuccess",
            "ExistingSourceCaseResponse",
            "RejectedResponse",
        )
    ]
    issue = schema["$defs"]["ExistingSourceCaseResponse"]["properties"]["issue"]
    assert {"$ref": "#/$defs/LinearIssue"} in issue["anyOf"]


def test_the_policy_is_one_resource_with_no_variants(tmp_path: Path) -> None:
    """Lists resources and templates and checks the routing policy is the only resource and that
    no template offers variants of it: there is one policy until a team brings rules of its own.
    """
    server = catalog_server(tmp_path)
    resources = asyncio.run(server.list_resources())
    templates = asyncio.run(server.list_resource_templates())

    assert [str(resource.uri) for resource in resources] == ["support://policies/ticket_routing.md"]
    assert templates == []


def test_prompts_expose_incident_escalation(tmp_path: Path) -> None:
    """Lists prompts and checks `incident_escalation` is the only one."""
    prompts = asyncio.run(catalog_server(tmp_path).list_prompts())

    assert [prompt.name for prompt in prompts] == ["incident_escalation"]


def test_prompt_failure_is_a_controlled_protocol_error(unguarded_client: TestClient) -> None:
    """Renders the prompt with no credential on the unguarded app and checks the error is
    `INVALID_PARAMS` with the governance message, not the SDK's generic `Error rendering prompt`
    with code 0.

    Prompts preserve only `MCPError`; anything else is rewrapped into an opaque ValueError.
    """
    error = rpc(
        unguarded_client,
        "prompts/get",
        {"name": "incident_escalation", "arguments": {"incident": "outage"}},
        error="missing authorization header",
    )

    assert error["code"] == INVALID_PARAMS
    # The SDK's rewrap signature: a generic message with code 0 and a logged traceback.
    assert error["code"] != 0
    assert "Error rendering prompt" not in error["message"]


def test_prompt_get_returns_policy_first_framing(client: TestClient) -> None:
    """Renders `incident_escalation` and checks the text includes the incident given and states
    that an independent operator decides.

    The policy is read once, through `read_policy`, which starts the run: the prompt must not
    also send the agent to the resource, which would fetch the same text twice and audit the extra
    read under a run of its own.
    """
    result = rpc(
        client,
        "prompts/get",
        {"name": "incident_escalation", "arguments": {"incident": "payments failing"}},
    )
    text = "\n".join(
        message["content"]["text"]
        for message in result["messages"]
        if message["content"]["type"] == "text"
    )

    assert "payments failing" in text
    assert "independent operator decision" in text
    assert "calling read_policy without a run_id" in text
    assert "support://" not in text


def test_the_escalation_reads_the_policy_once_under_its_run(client: TestClient) -> None:
    """Follows the prompt's first step: one `read_policy` call without a run id.

    Checks the call returns the policy in force and the run it started, and that the run's audit
    trail holds exactly one policy read, filed under that run.
    """
    rpc(client, "prompts/get", {"name": "incident_escalation", "arguments": {"incident": "x"}})
    policy = call_tool(client, "read_policy", {})

    assert policy["content"] == load_policy(None).content
    run_id = policy["run_id"]
    events = client.get(f"/trace/{run_id}").json()["events"]
    assert [(event["run_id"], event["event_type"]) for event in events] == [(run_id, "policy.read")]
