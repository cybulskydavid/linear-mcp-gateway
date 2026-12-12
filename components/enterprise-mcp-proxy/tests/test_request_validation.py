"""A request the routes cannot parse is refused without repeating what was sent."""

from __future__ import annotations

import json

import pytest
from fastapi import status
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from starlette.requests import Request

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
    """Asks for a page of a run's trail of a size above the largest, and of one that is no number.

    Checks each 422 names the query parameter and what it allows, and does not hold the value sent.
    """
    response = client.get("/trace/run-any", params={"limit": limit})

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert response.json() == {"detail": [refusal]}
    assert limit not in response.text


def test_a_refusal_whose_message_is_not_known_to_be_safe_gets_the_gateway_s_own() -> None:
    """Renders refusals of types the routes do not produce today, each quoting the value sent.

    Checks each keeps its type and place, its message is the gateway's own, and nothing of the
    value, its context or Pydantic's message reaches the answer.
    """
    error = RequestValidationError(
        [
            {
                "type": "value_error",
                "loc": ("body", "title"),
                "msg": f"Value error, {SENT} is not allowed",
                "input": SENT,
                "ctx": {"error": ValueError(f"{SENT} is not allowed")},
            },
            {
                "type": "union_tag_invalid",
                "loc": ("body", "kind"),
                "msg": f"Input tag '{SENT}' found using 'kind' does not match any expected tag",
                "input": {"kind": SENT},
                "ctx": {"tag": SENT, "discriminator": "'kind'", "expected_tags": "'a'"},
            },
        ]
    )

    response = handle_validation_error(Request({"type": "http"}), error)

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert json.loads(bytes(response.body)) == {
        "detail": [
            {"type": "value_error", "loc": ["body", "title"], "msg": "Input is not valid here"},
            {
                "type": "union_tag_invalid",
                "loc": ["body", "kind"],
                "msg": "Input is not valid here",
            },
        ]
    }
    assert SENT not in bytes(response.body).decode()
