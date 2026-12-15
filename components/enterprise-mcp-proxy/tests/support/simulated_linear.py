"""Linear at the other end of the adapter's network, for tests that go through the real adapter.

By default a team answers as a real one did on 2026-12-06: it keeps an issue under the id the
gateway gave it, refuses a second creation with that id, answers a lookup of an id it does not hold
with `Entity not found`, and reformats the markdown of a description. What Linear leaves
undocumented beyond that is the test's to set.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs

import httpx2
from pydantic import SecretStr

from proxy.integrations.linear.linear import LinearGraphQLAdapter

Answer = Callable[[httpx2.Request], httpx2.Response]
# What the team answers once it has created an issue, given the request and that issue.
CreationReply = Callable[[httpx2.Request, dict[str, Any]], httpx2.Response]

CLIENT_ID = "test-app"
CLIENT_SECRET = "test-app-secret"
# Linear's application tokens last thirty days.
TOKEN_LIFETIME = 2591999
TAKEN_ID = "conflict on insert of Issue"
NO_SUCH_ISSUE = "Entity not found: Issue"
_URL_ALONE = re.compile(r"https?://\S+")


def graphql_data(data: dict[str, Any]) -> httpx2.Response:
    return httpx2.Response(200, json={"data": data})


def graphql_error(status: int, kind: str, *messages: str) -> Answer:
    """Linear answering with a GraphQL error of this `extensions.type` for each message.

    `{id}` in a message stands for the issue id the request carried.
    """

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent = json.loads(request.content)["variables"]["input"]["id"]
        errors = [
            {"message": message.replace("{id}", sent), "extensions": {"type": kind}}
            for message in messages or ("the message",)
        ]
        return httpx2.Response(status, json={"errors": errors})

    return answer


def refused_credential(request: httpx2.Request) -> httpx2.Response:
    """Linear refusing the gateway's token, before it reads the request."""
    return httpx2.Response(401, json={"errors": [{"message": "not authenticated"}]})


def lost_answer(request: httpx2.Request, issue: dict[str, Any]) -> httpx2.Response:
    """The issue is created, and the answer saying so never arrives."""
    raise httpx2.ReadTimeout("the answer never arrived", request=request)


def linear_markdown(text: str) -> str:
    """The description as a real Linear team stored it: `-` bullets become `*`, a list whose bullet
    changes is set apart by blank lines, and a URL alone on its line becomes a link to itself."""
    lines: list[str] = []
    previous = None
    for line in text.split("\n"):
        bullet = line[:2] if line[:2] in ("- ", "* ") else None
        if bullet and previous and bullet != previous:
            lines += ["", ""]
        previous = bullet
        if bullet:
            line = "* " + line[2:]  # noqa: PLW2901 - the line is rewritten in place
        if _URL_ALONE.fullmatch(line):
            line = f"[{line}](<{line}>)"  # noqa: PLW2901 - the line is rewritten in place
        lines.append(line)
    return "\n".join(lines)


class SimulatedLinear:
    """A Linear team: its token endpoint and its GraphQL API, recording what the adapter sends.

    `answer`, while set, answers every GraphQL request in the team's place, and each of `answers`
    answers one request before it: a refused credential, a rate limit, or a test's own reply.
    `second` answers a creation whose id the team holds: an `Answer`, "refused" as a real team did,
    "returned" for the first issue, or "created" for another one under the same id. `stores` is
    what the team makes of a description. `search` answers a search, or is "first" for one that has
    not caught up with later issues. Without `keeps_ids`, a lookup answers with another id.
    `missing` is the message for an issue the team does not hold.
    """

    def __init__(  # noqa: PLR0913 - each behaviour of the simulation is a keyword
        self,
        *,
        answer: Answer | None = None,
        answers: list[Answer] | None = None,
        second: Answer | str = "refused",
        stores: Callable[[str], str] = linear_markdown,
        search: Answer | str | None = None,
        keeps_ids: bool = True,
        missing: str = NO_SUCH_ISSUE,
        prefix: str = "TEST",
        client_id: str = CLIENT_ID,
        client_secret: str = CLIENT_SECRET,
        token_lifetime: int | str = TOKEN_LIFETIME,
    ) -> None:
        self.answer = answer
        self.answers = list(answers or [])
        self.reply_to_creation: CreationReply | None = None
        self.issues: list[dict[str, Any]] = []
        self.creations = 0
        self.token_requests: list[dict[str, str]] = []
        self.graphql_authorizations: list[str] = []
        self._second = second
        self._stores = stores
        self._search = search
        self._keeps_ids = keeps_ids
        self._missing = missing
        self._prefix = prefix
        self._client_id = client_id
        self._client_secret = client_secret
        self._token_lifetime = token_lifetime

    @property
    def requests(self) -> int:
        """How many GraphQL requests reached the team."""
        return len(self.graphql_authorizations)

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self.handle)

    def adapter(self, team_id: str, **options: Any) -> LinearGraphQLAdapter:
        """The gateway's real adapter, connected to this team as its application."""
        return LinearGraphQLAdapter(
            team_id,
            client_id=self._client_id,
            client_secret=SecretStr(self._client_secret),
            transport=self.transport(),
            **options,
        )

    def handle(self, request: httpx2.Request) -> httpx2.Response:  # noqa: PLR0911 - one answer per kind of request
        if request.url.path == "/oauth/token":
            return self._token(request)
        self.graphql_authorizations.append(request.headers["Authorization"])
        if self.answers:
            return self.answers.pop(0)(request)
        if self.answer is not None:
            return self.answer(request)
        body = json.loads(request.content)
        if "issueCreate" in body["query"]:
            return self._create(request, body["variables"]["input"])
        if "issues(" in body["query"]:
            if callable(self._search):
                return self._search(request)
            found = self.issues[:1] if self._search == "first" else self.issues
            return graphql_data({"issues": {"nodes": found}})
        return self._look_up(body["variables"]["id"])

    def _token(self, request: httpx2.Request) -> httpx2.Response:
        credentials = f"{self._client_id}:{self._client_secret}".encode()
        assert request.headers["Authorization"] == f"Basic {base64.b64encode(credentials).decode()}"
        form = {key: value[0] for key, value in parse_qs(request.content.decode()).items()}
        self.token_requests.append(form)
        return httpx2.Response(
            200,
            json={
                "access_token": f"app-token-{len(self.token_requests)}",
                "token_type": "Bearer",
                "expires_in": self._token_lifetime,
                "scope": "read issues:create",
            },
        )

    def _create(self, request: httpx2.Request, sent: dict[str, Any]) -> httpx2.Response:
        self.creations += 1
        known = [issue for issue in self.issues if issue["id"] == sent["id"]]
        if known and callable(self._second):
            return self._second(request)
        if known and self._second == "returned":
            return graphql_data({"issueCreate": {"success": True, "issue": known[0]}})
        if known and self._second == "refused":
            return graphql_error(200, "invalid input", TAKEN_ID)(request)
        identifier = f"{self._prefix}-{len(self.issues) + 1}"
        issue = {
            "id": sent["id"],
            "identifier": identifier,
            "title": sent["title"],
            "priority": sent["priority"],
            "url": f"https://linear.app/example/issue/{identifier}",
            "team": {"id": sent["teamId"]},
            "description": self._stores(sent["description"]),
        }
        self.issues.append(issue)
        if self.reply_to_creation is not None:
            return self.reply_to_creation(request, issue)
        return graphql_data({"issueCreate": {"success": True, "issue": issue}})

    def _look_up(self, issue_id: str) -> httpx2.Response:
        found = [issue for issue in self.issues if issue["id"] == issue_id]
        if not found:
            missing = {"message": self._missing, "path": ["issue"]}
            return httpx2.Response(200, json={"data": None, "errors": [missing]})
        other = {} if self._keeps_ids else {"id": "00000000-0000-4000-8000-0000000000ff"}
        return graphql_data({"issue": found[0] | other})
