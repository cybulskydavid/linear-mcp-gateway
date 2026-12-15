import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import httpx2
import pytest
from opentelemetry import trace
from pydantic import SecretStr, ValidationError

from proxy.integrations.linear.base import LinearAdapter
from proxy.integrations.linear.errors import (
    LinearGraphQLResponseError,
    LinearIssueIdMismatch,
    LinearIssueNotFound,
    LinearRateLimited,
    LinearRefusedCredential,
    LinearUnavailable,
)
from proxy.integrations.linear.linear import (
    LinearGraphQLAdapter,
)
from proxy.integrations.linear.linear_config import LinearSettings
from proxy.integrations.linear.operation_identity import derived_issue_id, operation_description
from support.gateway_helpers import gateway_settings, linear_settings
from support.simulated_linear import SimulatedLinear, refused_credential

TEAM = "12345678-1234-1234-1234-123456789abc"
ISSUE = "803bd912-57b4-4d4a-acb6-2843b01a0408"
CLIENT_ID = "gateway-app"
CLIENT_SECRET = "gateway-app-secret"


def test_an_adapter_must_implement_search_and_creation() -> None:
    """Rejects an adapter that implements neither operation before it can be used."""
    with pytest.raises(TypeError, match=r"create_issue.*search_issues"):
        LinearAdapter()


def _linear(**behaviour) -> SimulatedLinear:
    """A team the gateway's application, with this file's credentials, is connected to."""
    return SimulatedLinear(
        prefix="ENG", client_id=CLIENT_ID, client_secret=CLIENT_SECRET, **behaviour
    )


def _graphql_adapter(respond):
    return _linear(answer=respond).adapter(TEAM)


def issue():
    """Returns a well-formed Linear issue node for the mock transport to answer with."""
    return {
        "id": "12345678-1234-1234-1234-123456789def",
        "identifier": "ENG-123",
        "title": "Payment outage",
        "description": "Incident",
        "priority": 1,
        "url": "https://linear.app/example/issue/ENG-123/payment-outage",
        "team": {"id": TEAM},
    }


def test_real_adapter_uses_fixed_team_and_returns_browser_url():
    """Drives a search and a create against a mock GraphQL transport.

    Checks both requests go to Linear with a bearer token, that the search filter and the
    create input both pin the configured team id, that the created issue carries a browser URL, and
    that the idempotency key is folded into the description.
    """
    calls = []

    def respond(request):
        assert str(request.url) == "https://api.linear.app/graphql"
        assert request.headers["Authorization"] == "Bearer app-token-1"
        payload = json.loads(request.content)
        calls.append(payload)
        if "mutation" in payload["query"]:
            created = issue() | {"id": payload["variables"]["input"]["id"]}
            return httpx2.Response(
                200, json={"data": {"issueCreate": {"success": True, "issue": created}}}
            )
        return httpx2.Response(200, json={"data": {"issues": {"nodes": [issue()]}}})

    adapter = _graphql_adapter(respond)
    found = adapter.search_issues(query="payment", limit=3)
    created = adapter.create_issue(
        title="Payment outage",
        description="Incident",
        priority=1,
        issue_id=ISSUE,
        idempotency_key="idem-test",
    )
    assert found[0].issue_id == created.issue_id == "ENG-123"
    assert created.url.startswith("https://linear.app/")
    assert calls[0]["variables"]["filter"]["team"]["id"]["eq"] == TEAM
    assert calls[1]["variables"]["input"]["teamId"] == TEAM
    assert calls[1]["variables"]["input"]["description"] == operation_description(
        "Incident", "idem-test"
    )
    assert calls[1]["variables"]["input"]["id"] == created.uuid == ISSUE


def test_persisted_operation_identity_is_stable():
    # The id every operation stored before revision 0003 gave its issue.
    assert derived_issue_id("linear-issue\noperation-a") == ISSUE
    assert derived_issue_id("operation-b") != derived_issue_id("operation-a")
    assert operation_description("Incident", "operation-a") == (
        "Incident\n\nMCP operation: "
        "ce1320a1b6ff2e4231a1f795bbbcea7b06ae19df330997ba21b135687461a113"
    )


def _errors(*messages: str, path: tuple[str, ...] | None = ("issue",), data=None) -> dict:
    where = {} if path is None else {"path": list(path)}
    return {"data": data, "errors": [{"message": text, **where} for text in messages]}


NO_ISSUE = "Entity not found: Issue"
PARTIAL = {"issue": {"id": "12345678-1234-1234-1234-123456789def"}}


@pytest.mark.parametrize(
    "status,answer,missing",
    [
        (200, _errors(NO_ISSUE), True),
        (200, _errors("Entity not found"), True),
        (200, _errors("Entity not found: Issue - Could not find referenced Issue."), True),
        (200, _errors(NO_ISSUE, data={"issue": None}), True),
        (400, _errors(NO_ISSUE), True),
        (422, _errors(NO_ISSUE), True),
        # An issue that is there, with a field that could not be read.
        (200, _errors("Entity not found: Team", path=("issue", "team"), data=PARTIAL), False),
        (200, _errors("Entity not found: Team", path=("issue", "team")), False),
        (200, _errors(NO_ISSUE, data=PARTIAL), False),
        (200, _errors("Entity not found: Team"), False),
        (200, _errors(NO_ISSUE, path=None), False),
        (200, _errors(NO_ISSUE, path=("issues",)), False),
        (200, _errors(NO_ISSUE, "Internal server error"), False),
        (200, _errors("Internal server error"), False),
        (200, _errors("Cannot say whether the entity not found earlier exists"), False),
        (200, {"data": None, "errors": ["Entity not found: Issue"]}, False),
        (200, {"data": None, "errors": [{"message": NO_ISSUE, "path": ["issue"]}, "x"]}, False),
        (403, _errors(NO_ISSUE), False),
        (500, _errors(NO_ISSUE), False),
        (400, "not JSON", False),
    ],
)
def test_only_linears_own_word_says_an_issue_does_not_exist(
    status: int, answer: dict | str, missing: bool
) -> None:
    """Looks an issue up and gets each kind of answer that holds none.

    Checks that only Linear saying the issue was not found, and nothing else, counts as that. Any
    other failure leaves open whether the issue exists.
    """
    response = (
        httpx2.Response(status, text=answer)
        if isinstance(answer, str)
        else httpx2.Response(status, json=answer)
    )
    adapter = _graphql_adapter(lambda _: response)
    with pytest.raises(Exception) as failed:
        adapter.get_issue("OPS-1")
    assert isinstance(failed.value, LinearIssueNotFound) is missing


@pytest.mark.parametrize("data", [{}, {"issue": None}], ids=["missing-issue", "null-issue"])
def test_lookup_rejects_missing_or_null_issue_without_graphql_error(
    data: dict[str, object],
) -> None:
    def respond(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"data": data})

    with closing(_graphql_adapter(respond)) as adapter, pytest.raises(ValidationError):
        adapter.get_issue("OPS-1")


LIMITED = {"errors": [{"message": "Rate limit exceeded", "extensions": {"code": "RATELIMITED"}}]}
OTHER_CODE = {"errors": [{"message": "Slow down", "extensions": {"code": "OTHER"}}]}


@pytest.mark.parametrize(
    "status,answer,headers,retry_after",
    [
        (429, LIMITED, {"Retry-After": "60"}, 60.0),
        (429, LIMITED, {}, None),
        (429, LIMITED, {"Retry-After": "Wed, 02 Dec 2026 10:00:00 GMT"}, None),
        (429, LIMITED, {"Retry-After": "-5"}, None),
        (429, {**LIMITED, "data": None}, {"Retry-After": "60"}, 60.0),
        # A 429 of something in between, which may have passed the request on, and answers that are
        # not only the limiter's.
        (429, "too many requests", {"Retry-After": "60"}, False),
        (429, OTHER_CODE, {"Retry-After": "60"}, False),
        (429, {"errors": LIMITED["errors"] + OTHER_CODE["errors"]}, {}, False),
        (429, {"errors": [{"extensions": {"code": ["RATELIMITED"]}}]}, {}, False),
        (429, {"errors": [*LIMITED["errors"], {"extensions": {"code": {}}}]}, {}, False),
        (429, {"errors": []}, {}, False),
        (429, {**LIMITED, "data": {"issueCreate": {"success": True}}}, {}, False),
        (429, {"errors": [{"message": "Rate limit exceeded"}]}, {}, False),
        (200, LIMITED, {"Retry-After": "60"}, False),
        (503, LIMITED, {"Retry-After": "60"}, False),
    ],
)
def test_only_linears_rate_limiter_counts_as_not_carried_out(
    status: int, answer: dict | str, headers: dict, retry_after: float | bool | None
) -> None:
    """Answers a creation with the documented refusal of Linear's rate limiter, and with answers
    that resemble it.

    Checks only the first counts as a request Linear did not carry out, with the wait it asked for.
    """
    calls = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        content = {"text": answer} if isinstance(answer, str) else {"json": answer}
        return httpx2.Response(status, headers=headers, **content)

    adapter = _graphql_adapter(respond)
    with pytest.raises(Exception) as failed:
        adapter.create_issue(
            title="Outage", description="Now", priority=1, issue_id=ISSUE, idempotency_key="k"
        )
    assert len(calls) == 1
    if retry_after is False:
        assert not isinstance(failed.value, LinearUnavailable)
        if status != 200:
            assert isinstance(failed.value, httpx2.HTTPStatusError)
    else:
        assert isinstance(failed.value, LinearRateLimited)
        assert failed.value.retry_after == retry_after


@pytest.mark.parametrize(
    "failure", ["timeout", "graphql", "wrong-team", "malformed", "unsuccessful"]
)
def test_adapter_does_not_retry_mutations_or_accept_invalid_results(failure):
    """Fails a create five different ways: a read timeout, a GraphQL error, an issue returned for
    the wrong team, a response missing the URL, and `success: false`.

    Each must raise, and the transport must have been called exactly once — no retries.
    """
    calls = []

    def respond(request):
        calls.append(request)
        if failure == "timeout":
            raise httpx2.ReadTimeout("test timeout")
        if failure == "graphql":
            return httpx2.Response(200, json={"errors": [{"message": "test error"}]})
        result = issue() | {"id": json.loads(request.content)["variables"]["input"]["id"]}
        if failure == "wrong-team":
            result["team"]["id"] = "00000000-0000-0000-0000-000000000000"
        if failure == "malformed":
            del result["url"]
        return httpx2.Response(
            200,
            json={"data": {"issueCreate": {"success": failure != "unsuccessful", "issue": result}}},
        )

    adapter = _graphql_adapter(respond)
    with pytest.raises((RuntimeError, ValidationError, httpx2.ReadTimeout)):
        adapter.create_issue(
            title="Payment outage",
            description="Incident",
            priority=1,
            issue_id=ISSUE,
            idempotency_key="idem-test",
        )
    assert len(calls) == 1


@pytest.mark.parametrize(
    "data",
    [{}, {"issues": None}, {"issues": {}}, {"issues": {"nodes": {}}}],
    ids=["missing-issues", "null-issues", "missing-nodes", "nodes-not-a-list"],
)
def test_search_rejects_malformed_results(data: dict[str, object]) -> None:
    def respond(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"data": data})

    with closing(_graphql_adapter(respond)) as adapter, pytest.raises(ValidationError):
        adapter.search_issues(query="outage", limit=3)


@pytest.mark.parametrize(
    "data",
    [{}, {"issueCreate": None}, {"issueCreate": {"success": 1}}],
    ids=["missing-result", "null-result", "success-not-a-boolean"],
)
def test_create_rejects_malformed_results(data: dict[str, object]) -> None:
    calls = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        return httpx2.Response(200, json={"data": data})

    with closing(_graphql_adapter(respond)) as adapter, pytest.raises(ValidationError):
        _create(adapter)

    assert len(calls) == 1


@pytest.mark.parametrize("errors", [None, False, "", {}, []])
def test_create_rejects_an_invalid_graphql_errors_field(errors: object) -> None:
    calls = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        issue_id = json.loads(request.content)["variables"]["input"]["id"]
        created = {"success": True, "issue": issue() | {"id": issue_id}}
        return httpx2.Response(200, json={"data": {"issueCreate": created}, "errors": errors})

    with closing(_graphql_adapter(respond)) as adapter, pytest.raises(LinearGraphQLResponseError):
        _create(adapter)

    assert len(calls) == 1


def test_create_rejects_non_json_graphql_response() -> None:
    calls = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        return httpx2.Response(200, text="<html>Service unavailable</html>")

    with closing(_graphql_adapter(respond)) as adapter, pytest.raises(LinearGraphQLResponseError):
        _create(adapter)

    assert len(calls) == 1


def test_an_issue_with_a_different_uuid_is_not_a_confirmed_creation():
    """Rejects an apparent success when Linear returns a UUID different from the one requested."""
    calls = []

    def respond(request):
        calls.append(request)
        return httpx2.Response(
            200, json={"data": {"issueCreate": {"success": True, "issue": issue()}}}
        )

    with closing(_graphql_adapter(respond)) as adapter, pytest.raises(LinearIssueIdMismatch):
        _create(adapter)
    assert len(calls) == 1


@pytest.mark.parametrize("team_id", ["", "ENG", TEAM.upper()])
def test_the_linear_connection_needs_a_team_given_by_its_uuid(team_id: str) -> None:
    """Builds the Linear settings with no team, a team key and an uppercase UUID, and expects
    `ValidationError` each time; then checks a canonical UUID is accepted as it is."""
    with pytest.raises(ValidationError, match="LINEAR_TEAM_ID must be a canonical UUID"):
        LinearSettings(team_id=team_id, client_id=CLIENT_ID, client_secret=CLIENT_SECRET)
    settings = LinearSettings(team_id=TEAM, client_id=CLIENT_ID, client_secret=CLIENT_SECRET)
    assert settings.team_id == TEAM


def test_only_the_reconciliation_lookup_selects_the_description():
    """Runs a search, a creation and a lookup against a mock GraphQL transport and checks which
    queries select `description`.

    Only the lookup does: reconciliation compares the description, which carries the operation
    marker, while a search or a creation would fetch every issue body only to discard it.
    """
    queries = []

    def respond(request):
        payload = json.loads(request.content)
        query = payload["query"]
        queries.append(query)
        if "mutation" in query:
            created = issue() | {"id": payload["variables"]["input"]["id"]}
            data = {"issueCreate": {"success": True, "issue": created}}
        elif "issues(" in query:
            data = {"issues": {"nodes": [issue()]}}
        else:
            data = {"issue": issue()}
        return httpx2.Response(200, json={"data": data})

    adapter = _graphql_adapter(respond)
    adapter.search_issues(query="payment", limit=3)
    adapter.create_issue(
        title="Payment outage",
        description="Incident",
        priority=1,
        issue_id=ISSUE,
        idempotency_key="idem-test",
    )
    looked_up = adapter.get_issue("ENG-123")

    search, create, lookup = queries
    assert "description" not in search
    assert "description" not in create
    assert "description" in lookup
    assert looked_up.description == "Incident"


def _app_adapter(linear: SimulatedLinear, clock=None) -> LinearGraphQLAdapter:
    return linear.adapter(TEAM, **({"clock": clock} if clock else {}))


def _create(adapter: LinearGraphQLAdapter):
    """Creates an issue for an operation of its own, so no two calls send the same id."""
    return adapter.create_issue(
        title="Payment outage",
        description="Incident",
        priority=1,
        issue_id=str(uuid4()),
        idempotency_key=uuid4().hex,
    )


def test_the_gateways_application_authenticates_with_one_shared_token():
    """Creates two issues as the gateway's Linear application.

    Checks one client-credentials token was requested, with the client id and secret over HTTP
    Basic and exactly the scopes the gateway needs, and that both GraphQL calls carried it as a
    bearer token.
    """
    linear = _linear()
    adapter = _app_adapter(linear)

    _create(adapter)
    _create(adapter)

    assert linear.token_requests == [
        {"grant_type": "client_credentials", "scope": "read,issues:create"}
    ]
    assert linear.graphql_authorizations == ["Bearer app-token-1", "Bearer app-token-1"]


@pytest.mark.parametrize("lifetime", [100, "100"])
def test_the_token_is_renewed_before_it_lapses(lifetime: int | str):
    """Gets a token that lives 100 seconds, then calls again after 89 and after 91.

    Checks the first is still served by the old token and the second by a new one: renewal comes
    a tenth of the lifetime early, a day early for Linear's thirty-day tokens.
    """
    now = [0.0]
    linear = _linear(token_lifetime=lifetime)
    adapter = _app_adapter(linear, clock=lambda: now[0])

    _create(adapter)
    now[0] = 89.0
    _create(adapter)
    now[0] = 91.0
    _create(adapter)

    assert linear.graphql_authorizations == [
        "Bearer app-token-1",
        "Bearer app-token-1",
        "Bearer app-token-2",
    ]


def test_a_refused_token_is_renewed_and_the_request_sent_once_more(recorded_spans):
    """Has Linear answer the first creation with 401, then accept.

    Checks the adapter fetched a new token and sent the creation exactly once more with it. A 401
    is refused before the request is read, so the resend cannot create anything twice.
    """
    linear = _linear(answers=[refused_credential])

    with (
        closing(_app_adapter(linear)) as adapter,
        trace.get_tracer(__name__).start_as_current_span("test.creation") as parent,
    ):
        created = _create(adapter)

    assert created.issue_id == "ENG-1"
    assert linear.graphql_authorizations == ["Bearer app-token-1", "Bearer app-token-2"]
    outbound = [
        span for span in recorded_spans.get_finished_spans() if span.kind is trace.SpanKind.CLIENT
    ]
    assert [span.name for span in outbound] == [
        "linear.oauth.token",
        "linear.graphql Create",
        "linear.oauth.token",
        "linear.graphql Create",
    ]
    statuses = [span.attributes["http.response.status_code"] for span in outbound]
    assert statuses == [200, 401, 200, 200]
    assert [span.attributes["http.request.resend_count"] for span in outbound[1::2]] == [0, 1]
    assert outbound[1].status.status_code is trace.StatusCode.ERROR
    for span in outbound:
        assert span.parent == parent.get_span_context()
        assert all(
            value not in span.to_json()
            for value in (CLIENT_SECRET, "app-token-", "Payment outage", "Incident")
        )
    assert outbound[1].attributes["graphql.document"].startswith("mutation Create(")


def test_failed_renewal_does_not_leave_the_rejected_token_cached() -> None:
    token_responses = iter(
        [
            httpx2.Response(200, json={"access_token": "old-token", "expires_in": 100}),
            httpx2.Response(503),
            httpx2.Response(200, json={"access_token": "new-token", "expires_in": 100}),
        ]
    )
    calls = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/oauth/token":
            calls.append("/oauth/token")
            return next(token_responses)

        authorization = request.headers["Authorization"]
        calls.append(authorization)
        if authorization == "Bearer old-token":
            return httpx2.Response(401)
        return httpx2.Response(200, json={"data": {"issues": {"nodes": []}}})

    adapter = LinearGraphQLAdapter(
        TEAM,
        client_id=CLIENT_ID,
        client_secret=SecretStr(CLIENT_SECRET),
        transport=httpx2.MockTransport(respond),
    )
    with closing(adapter):
        with pytest.raises(LinearUnavailable):
            adapter.search_issues(query="outage", limit=3)
        assert adapter.search_issues(query="outage", limit=3) == []

    assert calls == [
        "/oauth/token",
        "Bearer old-token",
        "/oauth/token",
        "/oauth/token",
        "Bearer new-token",
    ]


def test_concurrent_refusals_of_the_same_token_share_one_renewal():
    both_sent = Barrier(2, timeout=5)

    class ConcurrentLinear(SimulatedLinear):
        def handle(self, request):
            if request.headers["Authorization"] == "Bearer app-token-1":
                self.graphql_authorizations.append(request.headers["Authorization"])
                both_sent.wait()
                return httpx2.Response(401)
            return super().handle(request)

    linear = ConcurrentLinear(prefix="ENG", client_id=CLIENT_ID, client_secret=CLIENT_SECRET)
    with closing(_app_adapter(linear)) as adapter, ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                adapter.create_issue,
                title="Outage",
                description="",
                priority=1,
                issue_id=derived_issue_id(key),
                idempotency_key=key,
            )
            for key in ("first", "second")
        ]
        assert [future.result().uuid for future in futures] == [
            derived_issue_id("first"),
            derived_issue_id("second"),
        ]

    assert len(linear.token_requests) == 2
    assert linear.graphql_authorizations == ["Bearer app-token-1"] * 2 + ["Bearer app-token-2"] * 2


def test_a_second_refusal_is_final():
    """Has Linear refuse every creation with 401, and checks the adapter gives up after one
    renewal: two sends, two tokens, then an error."""
    linear = _linear(answer=refused_credential)

    with pytest.raises(LinearRefusedCredential):
        _create(_app_adapter(linear))
    assert len(linear.graphql_authorizations) == 2 and len(linear.token_requests) == 2


@pytest.mark.parametrize("status,refused", [(400, True), (401, True), (429, False), (503, False)])
def test_a_refused_application_is_told_from_an_unavailable_linear(status, refused):
    """Has Linear's token endpoint refuse the application, and fail for its own reasons.

    Both mean nothing was sent; only the first means trying again soon does not help.
    """
    adapter = LinearGraphQLAdapter(
        TEAM,
        transport=httpx2.MockTransport(lambda request: httpx2.Response(status, json={})),
        client_id=CLIENT_ID,
        client_secret=SecretStr(CLIENT_SECRET),
    )
    with pytest.raises(LinearUnavailable) as failure:
        adapter.ensure_ready()
    assert isinstance(failure.value, LinearRefusedCredential) is refused


def test_a_token_that_cannot_be_obtained_means_nothing_was_sent():
    """Has Linear's token endpoint fail, and checks `ensure_ready` says Linear is unavailable
    without quoting anything from the request, which carried the client secret."""
    graphql = []

    def respond(request):
        if "oauth/token" in str(request.url):
            return httpx2.Response(503, text=f"echo {request.headers['Authorization']}")
        graphql.append(request)
        return httpx2.Response(200, json={})

    adapter = LinearGraphQLAdapter(
        TEAM,
        transport=httpx2.MockTransport(respond),
        client_id=CLIENT_ID,
        client_secret=SecretStr(CLIENT_SECRET),
    )
    with pytest.raises(LinearUnavailable) as unavailable:
        adapter.ensure_ready()
    assert str(unavailable.value) == "" and unavailable.value.__cause__ is None
    assert graphql == []


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"expires_in": "NaN"}, id="nan"),
        pytest.param({"expires_in": "Infinity"}, id="infinity"),
        pytest.param({"expires_in": 0}, id="zero"),
        pytest.param({"expires_in": -1}, id="negative"),
        pytest.param({"expires_in": True}, id="boolean"),
        pytest.param({"expires_in": 10**400}, id="overflow"),
        pytest.param({"access_token": "token-ż"}, id="unicode"),
        pytest.param({"access_token": "token\n"}, id="newline"),
        pytest.param({"access_token": ""}, id="empty"),
        pytest.param({"token_type": "Basic"}, id="wrong-token-type"),
    ],
)
def test_invalid_token_response_prevents_graphql_request(fields: dict[str, object]) -> None:
    calls = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.url.path)
        return httpx2.Response(200, json={"access_token": "app-token", "expires_in": 100, **fields})

    adapter = LinearGraphQLAdapter(
        TEAM,
        transport=httpx2.MockTransport(respond),
        client_id=CLIENT_ID,
        client_secret=SecretStr(CLIENT_SECRET),
    )
    with closing(adapter), pytest.raises(LinearUnavailable) as failure:
        _create(adapter)

    assert str(failure.value) == ""
    assert calls == ["/oauth/token"]


@pytest.mark.parametrize(
    "failure,certain",
    [
        (httpx2.ConnectError("refused"), True),
        (httpx2.ConnectTimeout("slow"), True),
        (httpx2.PoolTimeout("busy"), True),
        (httpx2.WriteError("reset"), False),
        (httpx2.WriteTimeout("slow"), False),
        (httpx2.ReadError("reset"), False),
        (httpx2.ReadTimeout("slow"), False),
        (httpx2.RemoteProtocolError("closed"), False),
        (httpx2.ProxyError("refused"), False),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else "",
)
def test_only_a_connection_never_opened_counts_as_nothing_sent(failure, certain):
    """Fails a creation at each stage of the exchange.

    Checks that only failures before a connection opened are reported as Linear being unavailable,
    which lets the creation be tried again. After that, Linear may have received the request.
    """

    def respond(request):
        raise failure

    adapter = _graphql_adapter(respond)
    with pytest.raises(LinearUnavailable if certain else type(failure)):
        _create(adapter)


def test_a_refused_connection_is_recognised_on_a_real_socket():
    """Points the real transport at a local port nothing listens on, where no mock decides which
    exception the library raises, and checks the creation counts as never sent."""
    import socket
    from unittest.mock import patch

    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    adapter = LinearGraphQLAdapter(
        TEAM, client_id=CLIENT_ID, client_secret=SecretStr(CLIENT_SECRET)
    )
    with (
        patch(
            "proxy.integrations.linear.linear_auth.LinearAppToken.authorization",
            return_value="Bearer app-token",
        ),
        patch("proxy.integrations.linear.linear._GRAPHQL_URL", f"http://127.0.0.1:{port}/graphql"),
        pytest.raises(LinearUnavailable),
    ):
        _create(adapter)
    adapter.close()


@pytest.mark.parametrize(
    "credentials",
    [
        {"client_id": "app"},
        {"client_secret": "secret"},
        {"client_id": " ", "client_secret": " "},
        {},
    ],
    ids=["id-without-secret", "secret-without-id", "blank", "neither"],
)
def test_the_linear_adapter_needs_both_application_credentials(
    credentials: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Builds the Linear settings with missing, incomplete or blank application credentials, and
    nothing in the environment to fill them in. Checks each is refused before startup."""
    for name in ("LINEAR_CLIENT_ID", "LINEAR_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValidationError, match="requires LINEAR_CLIENT_ID and LINEAR_CLIENT_SECRET"):
        LinearSettings(team_id=TEAM, **credentials)


def test_the_linear_adapter_runs_as_the_gateways_application(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Builds the real adapter from the gateway's settings and checks which credentials it sends to
    Linear."""
    from proxy.integrations.linear.factory import build_linear_adapter

    linear = _linear()
    monkeypatch.setattr(
        "proxy.integrations.linear.factory.LinearGraphQLAdapter",
        partial(LinearGraphQLAdapter, transport=linear.transport()),
    )
    settings = gateway_settings(
        tmp_path,
        linear=linear_settings(team_id=TEAM, client_id=CLIENT_ID, client_secret=CLIENT_SECRET),
    )

    with closing(build_linear_adapter(settings)) as adapter:
        assert _create(adapter).issue_id == "ENG-1"

    assert len(linear.token_requests) == 1
    assert linear.graphql_authorizations == ["Bearer app-token-1"]
