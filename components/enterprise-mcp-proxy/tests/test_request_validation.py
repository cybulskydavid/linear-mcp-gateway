"""A request the routes cannot parse is refused without repeating what was sent."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

import pytest
from fastapi import Depends, FastAPI, Query, status
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict, Field, field_validator

from proxy.interfaces.http_errors import handle_validation_error

SENT = "zz-secret-value"


def test_a_malformed_approval_id_is_refused_without_quoting_it(client: TestClient) -> None:
    """Asks for the pending page of an id that is not a UUID, with no credential.

    Checks the 422 names the path parameter and says a UUID was expected, and that neither the
    value nor the character Pydantic would have pointed at appears in the answer.
    """
    response = TestClient(client.app).get(f"/approvals/{SENT}/pending")

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert response.json() == {
        "detail": [
            {
                "type": "uuid_parsing",
                "loc": ["path", "approval_request_id"],
                "msg": "Input should be a valid UUID",
            }
        ]
    }
    assert "secret" not in response.text
    assert "found" not in response.text


@pytest.mark.parametrize(
    ("limit", "refusal"),
    [
        (
            "20100",
            {
                "type": "less_than_equal",
                "loc": ["query", "limit"],
                "msg": "Input should be less than or equal to 200",
            },
        ),
        (
            "0",
            {
                "type": "greater_than_equal",
                "loc": ["query", "limit"],
                "msg": "Input should be greater than or equal to 1",
            },
        ),
        (
            SENT,
            {
                "type": "int_parsing",
                "loc": ["query", "limit"],
                "msg": "Input should be a valid integer, unable to parse string as an integer",
            },
        ),
    ],
)
def test_a_page_size_out_of_range_is_refused_without_quoting_it(
    client: TestClient, limit: str, refusal: dict[str, object]
) -> None:
    """Asks for a page of a run's trail of a size above the largest, below the smallest, and of one
    that is no number.

    Checks each 422 names the query parameter and what it allows, and does not hold the value sent.
    """
    response = client.get("/trace/run-any", params={"limit": limit})

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert response.json() == {"detail": [refusal]}
    assert limit not in response.text


class _Inner(BaseModel):
    count: Annotated[int, Field(alias="n")]


class _Cat(BaseModel):
    kind: Literal["cat"]


class _Dog(BaseModel):
    kind: Literal["dog"]


class _Probe(BaseModel):
    """A JSON body of the kind no route takes today: a model that forbids other fields."""

    model_config = ConfigDict(extra="forbid")

    title: str
    inner: _Inner
    tags: dict[str, int] = {}
    pet: Annotated[_Cat | _Dog, Field(discriminator="kind")] | None = None

    @field_validator("title")
    @classmethod
    def _plain(cls, value: str) -> str:
        if "secret" in value:
            raise ValueError(f"{value} is not allowed")
        return value


def _paged(size: Annotated[int, Query(alias="page-size", le=5)] = 1) -> int:
    return size


def _dated(before: Annotated[date | None, Query(le=date(2030, 1, 1))] = None) -> date | None:
    return before


@pytest.fixture
def probe() -> TestClient:
    """An app with the gateway's handler and one route that takes a `_Probe`.

    Its page size comes from a dependency, under an alias, and so does a day with a limit.
    """
    app = FastAPI()
    app.add_exception_handler(RequestValidationError, handle_validation_error)

    @app.post("/probe")
    def take(
        _: _Probe,
        __: Annotated[int, Depends(_paged)],
        ___: Annotated[date | None, Depends(_dated)],
    ) -> None:
        return None

    return TestClient(app)


def test_a_key_the_caller_named_is_left_out_of_the_place(probe: TestClient) -> None:
    """Sends forbidden fields, a mapping's key, a nested field and a page size, each refused.

    One forbidden field is named like a part of the request, `query`. Checks each place stops
    before the key the caller named, the nested field's and the page size's places stay whole,
    aliases included, and no key the caller named appears in the answer.
    """
    response = probe.post(
        "/probe",
        params={"page-size": 9},
        json={
            "title": "t",
            "inner": {"n": "x"},
            "tags": {SENT: "y"},
            "zz-secret-key": 1,
            "query": 1,
        },
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert sorted(response.json()["detail"], key=str) == sorted(
        [
            {
                "type": "less_than_equal",
                "loc": ["query", "page-size"],
                "msg": "Input should be less than or equal to 5",
            },
            {
                "type": "int_parsing",
                "loc": ["body", "inner", "n"],
                "msg": "Input should be a valid integer, unable to parse string as an integer",
            },
            {
                "type": "int_parsing",
                "loc": ["body", "tags"],
                "msg": "Input should be a valid integer, unable to parse string as an integer",
            },
            {"type": "extra_forbidden", "loc": ["body"], "msg": "Input is not valid here"},
            {"type": "extra_forbidden", "loc": ["body"], "msg": "Input is not valid here"},
        ],
        key=str,
    )
    assert "secret" not in response.text


def test_a_missing_field_and_a_limit_that_is_no_number_get_the_gateway_s_messages(
    probe: TestClient,
) -> None:
    """Sends a body without its title and a day after the latest allowed.

    Checks the missing field gets the gateway's own text, and the day's refusal, whose limit is a
    date, the gateway's general message, with neither day in it.
    """
    response = probe.post("/probe", params={"before": "2031-02-03"}, json={"inner": {"n": 1}})

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert sorted(response.json()["detail"], key=str) == sorted(
        [
            {"type": "missing", "loc": ["body", "title"], "msg": "Field required"},
            {
                "type": "less_than_equal",
                "loc": ["query", "before"],
                "msg": "Input is not valid here",
            },
        ],
        key=str,
    )
    assert "2031" not in response.text
    assert "2030" not in response.text


def test_a_refusal_whose_message_is_not_known_to_be_safe_gets_the_gateway_s_own(
    probe: TestClient,
) -> None:
    """Sends a title a validator refuses, quoting it, and a tag no member of a union has.

    Checks each keeps its type and place, its message is the gateway's own, and nothing of the
    value reaches the answer.
    """
    response = probe.post("/probe", json={"title": SENT, "inner": {"n": 1}, "pet": {"kind": SENT}})

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert sorted(response.json()["detail"], key=str) == sorted(
        [
            {"type": "value_error", "loc": ["body", "title"], "msg": "Input is not valid here"},
            {"type": "union_tag_invalid", "loc": ["body", "pet"], "msg": "Input is not valid here"},
        ],
        key=str,
    )
    assert "secret" not in response.text
