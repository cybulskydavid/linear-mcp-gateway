"""The HTML of the operator's pages: functions of what is shown, which read and change nothing.

Server-rendered with no script. Every value shown is escaped, because titles and descriptions are
the agent's text.
"""

from __future__ import annotations

from collections.abc import Mapping
from html import escape
from typing import Any

from fastapi.responses import HTMLResponse, RedirectResponse, Response

from proxy.core.decisions import KindReport
from proxy.core.operation import IN_FLIGHT_STATES
from proxy.identity.oidc import OperatorPrincipal
from proxy.models import (
    ApprovalOutcome,
    DecisionSummary,
    LinearIssue,
    PendingProposalsResponse,
    ReconciliationOutcome,
    priority_name,
)
from proxy.operations.create_linear_issue.kind import describe_target
from proxy.persistence import StoredOperation, Unfinished

BACK_TO_QUEUE = '<p><a href="/operator">Back to the queue</a></p>'
_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}
_STYLE = (
    "body{font-family:system-ui,sans-serif;max-width:52rem;margin:2rem auto;padding:0 1rem;"
    "line-height:1.45}pre{white-space:pre-wrap;background:#f4f4f4;padding:.75rem}"
    "table{border-collapse:collapse;width:100%}td,th{text-align:left;padding:.3rem .5rem;"
    "border-bottom:1px solid #ddd}textarea{width:100%}"
)
# Approvals the gateway still means to carry out, which can be withdrawn, and operations nobody
# knows the outcome of, which no decision closes and no agent retries.
_UNFINISHED: dict[Unfinished, tuple[str, str]] = {
    "approved": ("Approved and not carried out", "Tried until"),
    "in_flight": ("Operations to settle", "Sent to Linear"),
}
UNFINISHED_LISTS: tuple[Unfinished, ...] = tuple(_UNFINISHED)


def page(title: str, body: str, *, status_code: int = 200, who: str | None = None) -> Response:
    signed_in = f"<p>Signed in as {escape(who)}</p>" if who else ""
    html = (
        f"<!doctype html><html lang=en><head><meta charset=utf-8><title>{escape(title)}</title>"
        f"<style>{_STYLE}</style></head><body>{signed_in}<h1>{escape(title)}</h1>{body}"
        "</body></html>"
    )
    return HTMLResponse(html, status_code=status_code, headers=_HEADERS)


def redirect(location: str) -> Response:
    return RedirectResponse(location, status_code=303, headers=_HEADERS)


def message(text: str) -> str:
    return f"<p>{escape(text)}</p>"


def _proposal_path(approval_request_id: str) -> str:
    return f"/operator/proposals/{escape(approval_request_id)}"


def back_to_proposal(approval_request_id: str) -> str:
    return f'<p><a href="{_proposal_path(approval_request_id)}">Back</a></p>'


def _form(action: str, principal: OperatorPrincipal, content: str) -> str:
    """Every form carries the session's own token, so no other site can submit it."""
    return (
        f'<form method="post" action="{action}">'
        f'<input type="hidden" name="csrf" value="{escape(principal.csrf)}">{content}</form>'
    )


def _justification(rows: int) -> str:
    return (
        f'<p><label>Justification<br><textarea name="justification" rows="{rows}" '
        'minlength="3" maxlength="500" required></textarea></label></p>'
    )


def sign_out(principal: OperatorPrincipal) -> str:
    return _form("/operator/logout", principal, "<button>Sign out</button>")


def _case(source: Any) -> str:
    """A source case as `system:case_id`, from a model or a stored mapping, or `-`."""
    if not source:
        return "-"
    if isinstance(source, dict):
        return f"{source.get('system')}:{source.get('case_id')}"
    return f"{source.system}:{source.case_id}"


def queue(waiting: PendingProposalsResponse) -> str:
    """A page of the proposals waiting for a decision, with a link to the next one."""
    rows = "".join(
        "<tr>"
        f'<td><a href="{_proposal_path(p.approval_request_id)}">{escape(p.title)}</a></td>'
        f"<td>{escape(p.priority)}</td>"
        f"<td>{escape(_case(p.source))}</td>"
        f"<td>{escape(p.expires_at.isoformat())}</td>"
        "</tr>"
        for p in waiting.proposals
    )
    if waiting.proposals:
        body = (
            "<table><tr><th>Title</th><th>Priority</th><th>Source case</th><th>Expires</th></tr>"
            f"{rows}</table>"
        )
    elif waiting.next_after is not None:
        # Every proposal of the page was left out, and more follow: some may wait there.
        body = "<p>No proposal on this page can be listed; more follow on the next page.</p>"
    else:
        body = "<p>No proposals are waiting for a decision.</p>"
    if waiting.next_after is not None:
        body += f'<p><a href="/operator?after={escape(waiting.next_after)}">Next page</a></p>'
    return body


def unfinished(
    which: Unfinished,
    operations: list[tuple[StoredOperation, Mapping[str, Any] | None]],
    next_after: str | None,
) -> str:
    """A page of one of these lists, with a link to its next; nothing if it is empty.

    Each operation comes with its stored request if its own kind can read it, as its page reads
    it: one that cannot be read is named so.
    """
    if not operations:
        return ""
    heading, column = _UNFINISHED[which]
    rows = "".join(
        f'<tr><td><a href="{_proposal_path(str(o.approval_request_id))}">'
        f"{escape(str(request['title']) if request is not None else '(cannot be read)')}</a></td>"
        f"<td>{escape(o.status)}</td>"
        f"<td>{escape(str(o.expires_at if which == 'approved' else o.used_at))}</td></tr>"
        for o, request in operations
    )
    more = (
        f'<p><a href="/operator/unfinished/{which}?after={escape(next_after)}">'
        f"More: {heading.lower()}</a></p>"
        if next_after is not None
        else ""
    )
    return (
        f"<h2>{heading}</h2><table><tr><th>Title</th><th>State</th>"
        f"<th>{column}</th></tr>{rows}</table>{more}"
    )


def _share(value: float | None) -> str:
    return "-" if value is None else f"{value:.0%}"


def _duration(seconds: float | None) -> str:
    return "-" if seconds is None else f"{seconds / 60:.1f} min"


def summaries(reports: list[KindReport]) -> str:
    """How decisions went on each kind's proposals made in one window, a section for each."""
    sections = "".join(
        f"<h2>{escape(report.title)}</h2>{summary(report.summary, report.carried_out_label)}"
        for report in reports
    )
    windows = " ".join(
        f'<a href="/operator/summary?days={days}">{days} days</a>' for days in SUMMARY_WINDOWS
    )
    return f"{sections}<p>Other windows: {windows}</p>"


def summary(result: DecisionSummary, carried_out_label: str) -> str:
    """How decisions went on one kind's proposals made in one window."""
    rows = (
        ("Proposals", str(result.proposals)),
        ("Approved", str(result.approved)),
        ("Rejected", str(result.rejected)),
        ("Still open", str(result.open)),
        ("Expired undecided", str(result.expired_undecided)),
        ("Rejected of decided", _share(result.rejection_rate)),
        ("Time to decide, median", _duration(result.decision_seconds_median)),
        ("Time to decide, 90th percentile", _duration(result.decision_seconds_p90)),
        ("Duplicates prevented", str(result.duplicates_prevented)),
        (carried_out_label, str(result.carried_out)),
    )
    table = "".join(
        f"<tr><th>{escape(name)}</th><td>{escape(value)}</td></tr>" for name, value in rows
    )
    return (
        f"<p>Proposals made from {escape(result.since.isoformat())} "
        f"to {escape(result.until.isoformat())}.</p><table>{table}</table>"
    )


SUMMARY_WINDOWS = (7, 30, 90)
SUMMARY_LINK = '<p><a href="/operator/summary">How decisions went</a></p>'


def outcome(result: ApprovalOutcome[LinearIssue]) -> str:
    issue = result.issue
    if issue is None:
        link = ""
    elif issue.url:
        link = f'<p>Issue <a href="{escape(issue.url)}">{escape(issue.issue_id)}</a></p>'
    else:
        link = f"<p>Issue {escape(issue.issue_id)}</p>"
    return (
        f"<p>State: <strong>{escape(result.status)}</strong></p>{link}"
        f"<p>{escape(result.message)}</p>"
    )


def settled(result: ReconciliationOutcome) -> str:
    changed = "".join(f"<li>{escape(difference)}</li>" for difference in result.differences)
    return f"<p>The operation created {escape(result.issue_id)}, and is closed.</p>" + (
        f"<p>Changed since it was approved:</p><ul>{changed}</ul>" if changed else ""
    )


def proposal_details(proposal: StoredOperation, stored: dict[str, Any]) -> str:
    """The request as the operator reads it before deciding."""
    return (
        f"<p><strong>{escape(str(stored.get('title', '')))}</strong></p>"
        f"<pre>{escape(str(stored.get('description', '')))}</pre>"
        "<table>"
        f"<tr><th>Priority</th><td>{escape(priority_name(stored.get('priority', '')))}</td></tr>"
        f"<tr><th>Run</th><td>{escape(str(stored.get('run_id', '')))}</td></tr>"
        f"<tr><th>Source case</th><td>{escape(_case(stored.get('source')))}</td></tr>"
        f"<tr><th>Creates in</th><td>{escape(describe_target(stored))}</td></tr>"
        f"<tr><th>Proposed by</th><td>{escape(proposal.caller_id)}</td></tr>"
        f"<tr><th>Expires</th><td>{escape(str(proposal.expires_at))}</td></tr>"
        "</table>"
    )


def decision_forms(  # noqa: PLR0913 - each part of the forms is a keyword argument
    proposal: StoredOperation,
    principal: OperatorPrincipal,
    *,
    approval_request_id: str,
    status: str,
    standing: ApprovalOutcome[LinearIssue] | None,
    objection: Exception | None,
) -> str:
    """What the operator can still do with the proposal, which depends on where it stands.

    `standing` is shown once the proposal is no longer waiting for its first decision, and
    `objection` says why it cannot be approved, if something does.
    """
    action = _proposal_path(approval_request_id)
    approve, reject, body = "", "Reject", ""
    if status == "pending_approval":
        approve = (
            '<button name="decision" value="approve">Approve and create</button> '
            if objection is None
            else message(str(objection))
        )
    if standing is not None:
        body = outcome(standing)
    if status == "approved":
        reject = "Withdraw the approval"
        body += (
            "<h2>Withdraw the approval</h2><p>Until then the gateway carries it out as soon as "
            "it can. A withdrawal counts as a rejection, and is final.</p>"
        )
    if status in ("pending_approval", "approved"):
        body += _form(
            action,
            principal,
            f'<input type="hidden" name="request_hash" value="{escape(proposal.request_hash)}">'
            f"{_justification(3)}{approve}"
            f'<button name="decision" value="reject">{reject}</button>',
        )
    if proposal.state in IN_FLIGHT_STATES:
        body += (
            "<h2>Settle the outcome</h2>"
            "<p>The gateway looks the issue up in Linear by the id it gave it, or by the key you "
            "name. Nothing is created. An issue with another id is never taken for it: the rest "
            "can be copied.</p>"
            + _form(
                f"{action}/reconcile",
                principal,
                "<p><label>Issue key, if you found it yourself (optional)<br><input "
                'name="issue_id" maxlength="128"></label></p>'
                "<button>Look it up and settle the operation</button>",
            )
            + "<h2>Close it without an issue</h2>"
            "<p>If Linear finds none, the operation can be ended without one, five minutes "
            "after it was sent. Linear does not find an issue the gateway may not see, so look "
            "for yourself first. The gateway then does not try this request again, and its source "
            "case can be proposed again. A proposal for the case gives its issue the same id, so "
            "Linear holds at most one issue for the case, even if this request still reaches it."
            "</p>"
            + _form(
                f"{action}/close",
                principal,
                f"{_justification(2)}<button>Close without an issue</button>",
            )
        )
    return body
