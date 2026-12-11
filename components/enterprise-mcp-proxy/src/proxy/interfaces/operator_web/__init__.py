"""The operator's pages: sign in with the organization's account, review, decide, see the outcome.

This module routes requests. `session` knows who is asking, `views` what they are shown, and
`kinds` what is shown of each kind of operation, chosen by the name an operation is stored under. A
form is acted on only with the session's own token, so another site cannot submit a decision
through the operator's browser.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from html import escape
from typing import Annotated, Any

from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import Response
from pydantic import ValidationError

from proxy.core.kinds import ByKind
from proxy.core.operation import readable_request
from proxy.core.paging import parse_queue_cursor
from proxy.core.service import ProxyService
from proxy.errors import AuthorizationError, ProposalNotFound, ProxyError
from proxy.identity.oidc import OidcClient, OidcError, OperatorPrincipal, pkce_pair
from proxy.interfaces.operator_web import kinds, views
from proxy.interfaces.operator_web.actions import OperatorActions
from proxy.interfaces.operator_web.session import (
    OperatorSessions,
    return_path,
    same_token,
    sign_in_first,
)
from proxy.models import (
    PENDING_QUEUE_DEFAULT,
    ApprovalDecision,
    ClosingDecision,
    MadeT,
    ReconciliationDecision,
)
from proxy.persistence import StoredOperation, Unfinished
from proxy.settings import ProxySettings

__all__ = ["register_operator_pages"]


def _leads_nowhere(after: str | None) -> bool:
    """Whether a page was asked for by a cursor that is none of the gateway's."""
    try:
        return after is not None and not parse_queue_cursor(after)
    except ValueError:
        return True


def _refused(exc: ProxyError, approval_request_id: str, who: str) -> Response:
    return views.page(
        "Not recorded",
        views.message(str(exc)) + views.back_to_proposal(approval_request_id),
        status_code=403 if isinstance(exc, AuthorizationError) else 409,
        who=who,
    )


def _unjustified(who: str) -> Response:
    return views.page(
        "Not recorded",
        "<p>Give a justification of 3 to 500 characters.</p>",
        status_code=422,
        who=who,
    )


def register_operator_pages(
    app: FastAPI,
    *,
    service: ProxyService[MadeT],
    settings: ProxySettings,
    oidc: OidcClient,
    actions: OperatorActions[MadeT],
) -> None:
    """Add the sign-in and decision pages, served under `/operator`, which show an operation of
    each kind by that kind's pages."""
    sessions = OperatorSessions(settings)
    _register_sign_in(app, sessions, oidc)
    _register_review(app, sessions, service, kinds.KIND_PAGES)
    _register_decisions(app, sessions, actions, kinds.KIND_PAGES)


def _register_sign_in(app: FastAPI, sessions: OperatorSessions, oidc: OidcClient) -> None:
    @app.get("/operator/login", include_in_schema=False)
    def login(return_to: Annotated[str | None, Query(alias="next")] = None) -> Response:
        state, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        verifier, challenge = pkce_pair()
        try:
            location = oidc.authorization_url(state=state, nonce=nonce, code_challenge=challenge)
        except OidcError as exc:
            return views.page("Sign-in unavailable", views.message(str(exc)), status_code=502)
        response = views.redirect(location)
        # The page that sent them here, such as a proposal a notification linked to, is where the
        # sign-in ends; it travels in the signed cookie, not through the identity provider.
        sessions.start_login(
            response,
            {"state": state, "nonce": nonce, "verifier": verifier, "next": return_path(return_to)},
        )
        return response

    @app.get("/operator/callback", include_in_schema=False)
    def callback(request: Request, code: str | None = None, state: str | None = None) -> Response:
        started = sessions.started_login(request)
        if started is None or not code or not state or not same_token(state, started["state"]):
            return views.page(
                "Sign-in failed",
                "<p>This sign-in was not started here, or took too long. "
                '<a href="/operator/login">Sign in again</a>.</p>',
                status_code=400,
            )
        try:
            principal = oidc.sign_in(
                code=code, code_verifier=str(started["verifier"]), nonce=str(started["nonce"])
            )
        except OidcError as exc:
            response = views.page("Sign-in refused", views.message(str(exc)), status_code=403)
            sessions.end_login(response)
            return response
        response = views.redirect(return_path(started.get("next")))
        sessions.start(response, principal)
        sessions.end_login(response)
        return response

    @app.post("/operator/logout", include_in_schema=False)
    def logout(request: Request, csrf: Annotated[str, Form()]) -> Response:
        principal = sessions.signed_in(request)
        if principal is None or not same_token(csrf, principal.csrf):
            return views.page("Not signed out", "", status_code=403)
        response = views.page(
            "Signed out",
            "<p>Signed out of the gateway. Your organization's sign-in may still be active."
            ' <a href="/operator/login">Sign in again</a>.</p>',
        )
        sessions.end(response)
        return response


def _register_review(  # noqa: C901 - one branch per review page; to split in step 9
    app: FastAPI,
    sessions: OperatorSessions,
    service: ProxyService[MadeT],
    pages: ByKind[views.KindPages[Any]],
) -> None:
    """The pages that only show: the queue, the unfinished operations, and one proposal."""
    # The services an operation may have reached, as people know them.
    reached = " or ".join(
        sorted({execution.kind.integration_name for execution in service.executions})
    )

    def shown(operation: StoredOperation) -> tuple[views.KindPages[Any], dict[str, Any]] | None:
        """The pages of the operation's own kind, with its stored request, if that kind here can
        read it."""
        execution, kind_pages = service.executions.get(operation), pages.get(operation)
        if execution is None or kind_pages is None:
            return None
        request = readable_request(operation, execution.kind)
        return None if request is None else (kind_pages, request)

    def listed(operation: StoredOperation) -> str | None:
        """What a list calls the operation, by its own kind; None if that kind cannot read it."""
        found = shown(operation)
        return None if found is None else found[0].listed(found[1])

    def unfinished(which: Unfinished, after: str | None = None) -> str:
        operations, next_after = service.decisions.unfinished_operations(
            which, limit=PENDING_QUEUE_DEFAULT, after=after
        )
        return views.unfinished(
            which, [(o, listed(o)) for o in operations], next_after, reached=reached
        )

    @app.get("/operator", include_in_schema=False)
    def queue(request: Request, after: str | None = None) -> Response:
        principal = sessions.signed_in(request)
        if principal is None:
            return sign_in_first(request.url.path)
        if _leads_nowhere(after):
            return views.redirect("/operator")
        body = views.queue(
            service.decisions.pending_proposals(limit=PENDING_QUEUE_DEFAULT, after=after)
        )
        if after is not None:
            body += '<p><a href="/operator">First page</a></p>'
        else:
            body += "".join(unfinished(which) for which in views.UNFINISHED_LISTS)
            body += views.SUMMARY_LINK
        return views.page(
            "Proposals waiting for a decision",
            body + views.sign_out(principal),
            who=principal.name,
        )

    @app.get("/operator/summary", include_in_schema=False)
    def summary_page(request: Request, days: int = 30) -> Response:
        principal = sessions.signed_in(request)
        if principal is None:
            return sign_in_first(request.url.path)
        if days not in views.SUMMARY_WINDOWS:
            return views.redirect("/operator/summary")
        since = datetime.now(UTC) - timedelta(days=days)
        return views.page(
            "How decisions went",
            views.summaries(service.decisions.decision_summaries(since=since), pages)
            + views.BACK_TO_QUEUE
            + views.sign_out(principal),
            who=principal.name,
        )

    @app.get("/operator/unfinished/{which}", include_in_schema=False)
    def unfinished_page(request: Request, which: Unfinished, after: str | None = None) -> Response:
        principal = sessions.signed_in(request)
        if principal is None:
            return sign_in_first(request.url.path)
        if _leads_nowhere(after):
            return views.redirect("/operator")
        body = unfinished(which, after) or "<p>No more operations.</p>"
        return views.page(
            "Approved and unfinished",
            body + views.BACK_TO_QUEUE + views.sign_out(principal),
            who=principal.name,
        )

    @app.get("/operator/proposals/{approval_request_id}", include_in_schema=False)
    def proposal_page(request: Request, approval_request_id: str) -> Response:
        principal = sessions.signed_in(request)
        if principal is None:
            return sign_in_first(request.url.path)
        try:
            proposal = service.decisions.inspect_approval(approval_request_id)
        except ProposalNotFound:
            return views.page("Proposal not found", "", status_code=404, who=principal.name)
        found = shown(proposal)
        if found is None:
            return views.page(
                "Proposal",
                "<p>The stored request cannot be read, so nothing can be done with this proposal: "
                f"it can be neither decided nor carried out. State: {escape(proposal.status)}.</p>"
                + views.BACK_TO_QUEUE,
                who=principal.name,
            )
        kind_pages, stored = found
        details = kind_pages.details(proposal, stored)
        # Read once: it changes by itself when the proposal expires.
        status = proposal.status
        standing, objection = None, None
        if status == "pending_approval":
            objection = service.decisions.objection_to_approval(
                proposal, sessions.filed_under(principal)
            )
        else:
            standing = service.decisions.approval_status(approval_request_id)
        forms = views.decision_forms(
            proposal,
            principal,
            pages=kind_pages,
            approval_request_id=approval_request_id,
            status=status,
            standing=standing,
            objection=objection,
        )
        return views.page(
            "Proposal", details + forms + views.sign_out(principal), who=principal.name
        )


def _register_decisions(  # noqa: C901 - one branch per decision; to split in step 9
    app: FastAPI,
    sessions: OperatorSessions,
    actions: OperatorActions[MadeT],
    pages: ByKind[views.KindPages[Any]],
) -> None:
    """The forms that change something, and what each led to, as the operation's own kind's pages
    show it."""

    async def pages_before(approval_request_id: str) -> views.KindPages[Any] | None:
        """The pages of the operation's own kind, read before it is acted on, so that a failed read
        leaves nothing recorded. None if no operation has the id, or none of the gateway's kinds
        has the name it is filed under: the action refuses either, as it would without this read.
        """
        try:
            return pages.get(await actions.stored(approval_request_id))
        except ProposalNotFound:
            return None

    async def shown_by(
        before: views.KindPages[Any] | None, approval_request_id: str
    ) -> views.KindPages[Any]:
        """The pages read before the action, which found the operation. Read again only if the
        read before it did not: then the id had no operation yet, and the action found one."""
        if before is not None:
            return before
        return pages.of(await actions.stored(approval_request_id))

    def acting(principal: OperatorPrincipal) -> dict[str, str]:
        return {"approver_id": sessions.filed_under(principal), "approver_name": principal.name}

    @app.post("/operator/proposals/{approval_request_id}", include_in_schema=False)
    async def decide(  # noqa: PLR0913, PLR0917 - the form's fields are the route's arguments
        request: Request,
        approval_request_id: str,
        decision: Annotated[str, Form()],
        request_hash: Annotated[str, Form()],
        justification: Annotated[str, Form()],
        csrf: Annotated[str, Form()],
    ) -> Response:
        principal = sessions.sent_by(request, csrf)
        if isinstance(principal, Response):
            return principal
        if decision not in ("approve", "reject"):
            return views.page("Not recorded", "", status_code=400, who=principal.name)
        try:
            verdict = ApprovalDecision(request_hash=request_hash, justification=justification)
        except ValidationError:
            return _unjustified(principal.name)
        act = actions.approve if decision == "approve" else actions.reject
        before = await pages_before(approval_request_id)
        try:
            result = await act(approval_request_id, decision=verdict, **acting(principal))
        except ProxyError as exc:
            return _refused(exc, approval_request_id, principal.name)
        title = "Approved" if decision == "approve" else "Rejected"
        shown = views.outcome(result, await shown_by(before, approval_request_id))
        return views.page(title, shown + views.BACK_TO_QUEUE, who=principal.name)

    @app.post("/operator/proposals/{approval_request_id}/reconcile", include_in_schema=False)
    async def reconcile(
        request: Request,
        approval_request_id: str,
        csrf: Annotated[str, Form()],
        issue_id: Annotated[str, Form()] = "",
    ) -> Response:
        principal = sessions.sent_by(request, csrf)
        if isinstance(principal, Response):
            return principal
        try:
            decision = ReconciliationDecision(issue_id=issue_id.strip() or None)
        except ValidationError:
            return views.page(
                "Not recorded",
                "<p>An issue key has at most 128 characters.</p>",
                status_code=422,
                who=principal.name,
            )
        before = await pages_before(approval_request_id)
        try:
            result = await actions.reconcile(
                approval_request_id, decision=decision, **acting(principal)
            )
        except ProxyError as exc:
            return _refused(exc, approval_request_id, principal.name)
        shown = (await shown_by(before, approval_request_id)).settled(result)
        return views.page("Settled", shown + views.BACK_TO_QUEUE, who=principal.name)

    @app.post("/operator/proposals/{approval_request_id}/close", include_in_schema=False)
    async def close(
        request: Request,
        approval_request_id: str,
        csrf: Annotated[str, Form()],
        justification: Annotated[str, Form()],
    ) -> Response:
        principal = sessions.sent_by(request, csrf)
        if isinstance(principal, Response):
            return principal
        try:
            decision = ClosingDecision(justification=justification)
        except ValidationError:
            return _unjustified(principal.name)
        before = await pages_before(approval_request_id)
        try:
            result = await actions.close(
                approval_request_id, decision=decision, **acting(principal)
            )
        except ProxyError as exc:
            return _refused(exc, approval_request_id, principal.name)
        shown = views.outcome(result, await shown_by(before, approval_request_id))
        return views.page("Closed", shown + views.BACK_TO_QUEUE, who=principal.name)
