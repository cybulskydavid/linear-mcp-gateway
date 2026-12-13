"""The pause before a creation, delivered as the protocol's native interim result to a client
that can receive it, and turned back into an approval reference when the client resumes."""

from __future__ import annotations

from mcp.server.mcpserver.context import Context
from mcp.types import ElicitRequest, ElicitRequestURLParams, InputRequiredResult
from mcp.types.version import MODERN_PROTOCOL_VERSIONS

from proxy.core.errors import OperationConflict
from proxy.core.kinds import ApprovalPayload
from proxy.core.proposals import InputRequiredResponse
from proxy.settings import ProxySettings

# Carried on the native `input_required` result so a client can resume without parsing a URL.
APPROVAL_ID_META_KEY = "io.github.cybulskydavid/approval-request-id"

_APPROVAL_INPUT_KEY = "operator-approval"
PENDING_AFTER_DELIVERY = (
    "The approval request reached the client, but the operator has not decided yet. "
    "Nothing was created. Retry the same call, with the same arguments, after the operator "
    "approves."
)
_DISMISSED_AT_CLIENT = (
    "The approval request was dismissed at the client. Nothing was created, and no "
    "operator decision was recorded or changed."
)


def delivers_url_elicitation(ctx: Context) -> bool:
    """True when this client can actually receive the pause as the native interim result.

    The modern era is necessary but not sufficient. A client that negotiates 2026-07-28 without
    advertising URL-mode elicitation rejects an `InputRequiredResult` outright, so the pause would
    reach nobody and the caller would lose the approval reference it needs to retry. Claude Code
    is such a client. It gets the structured `input_required` response instead: the same pause,
    carried as data. Absent or partial capabilities fail closed onto that path.
    """
    if ctx.protocol_version not in MODERN_PROTOCOL_VERSIONS:
        return False
    elicitation = getattr(ctx.client_capabilities, "elicitation", None)
    return getattr(elicitation, "url", None) is not None


def operator_approval_required(
    pending: InputRequiredResponse, settings: ProxySettings
) -> InputRequiredResult:
    """Deliver the pause as the protocol's native interim result (URL-elicitation clients only).

    This is delivery, not authority. The URL points a human at instructions for the separate
    operator channel; accepting the elicitation approves nothing. `request_state` carries only
    the proposal reference, which the SDK seals, and the retry is still checked against the
    stored decision like any other approval reference.
    """
    approval_id = pending.approval_request_id
    return InputRequiredResult(
        input_requests={
            _APPROVAL_INPUT_KEY: ElicitRequest(
                params=ElicitRequestURLParams(
                    message=(
                        "This issue creation needs an independent operator decision. "
                        "Open the link for instructions. This client cannot approve it."
                    ),
                    url=f"{settings.public_base_url}/approvals/{approval_id}/pending",
                )
            )
        },
        request_state=approval_id,
        # `_meta` on the result survives the 2026-07-28 serializer; `elicitationId` does not.
        _meta={APPROVAL_ID_META_KEY: approval_id},
    )


def approval_from_input_responses(ctx: Context, request_state: str) -> ApprovalPayload:
    """Turn a native retry back into an ordinary approval reference.

    Only an explicit `accept` continues, and continuing means asking the service to verify the
    stored operator decision. Decline, cancel or a missing response stops here: the client may
    abandon the operation but can never authorize it.
    """
    response = (ctx.input_responses or {}).get(_APPROVAL_INPUT_KEY)
    if getattr(response, "action", None) != "accept":
        raise OperationConflict(_DISMISSED_AT_CLIENT)
    return ApprovalPayload(approval_request_id=request_state)
