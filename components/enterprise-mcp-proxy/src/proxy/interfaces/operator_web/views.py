"""The HTML of the operator's pages: functions of what is shown, which read and change nothing.

Server-rendered with no script. Every value shown is escaped, because titles and descriptions are
the agent's text, and the agent's text shows each character the rules for readable text refuse
as its code point. What a page shows of one kind of operation, such as what it asks for and what it
made, comes from that kind's pages (`kinds`).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from html import escape
from typing import Any, Protocol, TypeVar

from fastapi.responses import HTMLResponse, RedirectResponse, Response

from proxy.core.decisions import ApprovalOutcome, KindReport
from proxy.core.kinds import ByKind, MadeT
from proxy.core.measures import DecisionSummary
from proxy.core.operation import IN_FLIGHT_STATES
from proxy.core.settlement import ReconciliationOutcome
from proxy.identity.oidc import OperatorPrincipal
from proxy.operations.create_linear_issue.models import PendingProposalsResponse
from proxy.persistence import StoredOperation, Unfinished
from proxy.shared.validation import refused_at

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
# knows the outcome of, which no decision closes and no agent retries. `{reached}` is the services
# they may have reached.
_UNFINISHED: dict[Unfinished, tuple[str, str]] = {
    "approved": ("Approved and not carried out", "Tried until"),
    "in_flight": ("Operations to settle", "Sent to {reached}"),
}
UNFINISHED_LISTS: tuple[Unfinished, ...] = tuple(_UNFINISHED)

MadeT_contra = TypeVar("MadeT_contra", contravariant=True)

# A form on a proposal's page: the path it is sent to, under the proposal's, and what it holds.
FormFor = Callable[[str, str], str]


class KindPages(Protocol[MadeT_contra]):
    """What the operator's pages show of one kind of operation; each kind's are in `kinds`.

    A label is plain text, which the page escapes. Everything else is HTML, each value in it
    escaped, since a request holds the agent's text.
    """

    @property
    def title(self) -> str:
        """What operators call the kind, such as `Creating Linear issues`: the heading of its
        report. A label."""

    @property
    def carried_out_label(self) -> str:
        """What its report calls its operations carried out, such as `Issues created`. A label."""

    @property
    def approve_label(self) -> str:
        """The button that approves a proposal of the kind, which carries it out. A label."""

    def listed(self, request: Mapping[str, Any]) -> str:
        """What a list of operations calls one of the kind, by its stored request, which the kind
        can read. A label."""

    def details(self, proposal: StoredOperation, request: Mapping[str, Any]) -> str:
        """The proposal's stored request, which the kind can read, as the operator reads it before
        deciding."""

    def made(self, made: MadeT_contra) -> str:
        """What an operation of the kind made, with where to see it."""

    def settled(self, result: ReconciliationOutcome) -> str:
        """An operation of the kind settled against what it made."""

    def settling(self, form: FormFor) -> str:
        """The ways to end an operation of the kind whose outcome nobody knows, each with its form:
        `form("reconcile", ...)` settles it against what it made, `form("close", ...)` closes it
        without."""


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


def shown(text: str) -> str:
    """An agent's text, escaped, with each character the rules for readable text refuse shown as
    its code point: text stored before a rule refused it is seen in full, and what it would send
    with it."""
    refused = set(refused_at(text))
    return "".join(
        f"<mark>[U+{ord(character):04X}]</mark>" if at in refused else escape(character)
        for at, character in enumerate(text)
    )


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


def justification(rows: int) -> str:
    return (
        f'<p><label>Justification<br><textarea name="justification" rows="{rows}" '
        'minlength="3" maxlength="500" required></textarea></label></p>'
    )


def sign_out(principal: OperatorPrincipal) -> str:
    return _form("/operator/logout", principal, "<button>Sign out</button>")


def case(source: Any) -> str:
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
        f'<td><a href="{_proposal_path(p.approval_request_id)}">{shown(p.title)}</a></td>'
        f"<td>{escape(p.priority)}</td>"
        f"<td>{escape(case(p.source))}</td>"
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
    operations: list[tuple[StoredOperation, str | None]],
    next_after: str | None,
    *,
    reached: str,
) -> str:
    """A page of one of these lists, with a link to its next; nothing if it is empty.

    Each operation comes with what its own kind calls it, by its stored request, or None if that
    kind cannot read the request, as its page reads it: one that cannot be read is named so.
    `reached` names the services the gateway's operations reach, as people know them.
    """
    if not operations:
        return ""
    heading, column = _UNFINISHED[which]
    column = column.format(reached=reached)
    rows = "".join(
        f'<tr><td><a href="{_proposal_path(str(o.approval_request_id))}">'
        f"{shown(label) if label is not None else '(cannot be read)'}</a></td>"
        f"<td>{escape(o.status)}</td>"
        f"<td>{escape(str(o.expires_at if which == 'approved' else o.used_at))}</td></tr>"
        for o, label in operations
    )
    more = (
        f'<p><a href="/operator/unfinished/{which}?after={escape(next_after)}">'
        f"More: {heading.lower()}</a></p>"
        if next_after is not None
        else ""
    )
    return (
        f"<h2>{heading}</h2><table><tr><th>Title</th><th>State</th>"
        f"<th>{escape(column)}</th></tr>{rows}</table>{more}"
    )


def _share(value: float | None) -> str:
    return "-" if value is None else f"{value:.0%}"


def _duration(seconds: float | None) -> str:
    return "-" if seconds is None else f"{seconds / 60:.1f} min"


def summaries(reports: list[KindReport], pages: ByKind[KindPages[Any]]) -> str:
    """How decisions went on each kind's proposals made in one window, a section for each, under
    what the kind's pages call it."""
    sections = "".join(
        f"<h2>{escape(shown.title)}</h2>{summary(report.summary, shown.carried_out_label)}"
        for report in reports
        for shown in (pages.named(report.kind),)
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
        f"<p>Proposals made from {escape(result.since.isoformat())}, "
        f"read at {escape(result.until.isoformat())}.</p><table>{table}</table>"
    )


SUMMARY_WINDOWS = (7, 30, 90)
SUMMARY_LINK = '<p><a href="/operator/summary">How decisions went</a></p>'


def outcome(result: ApprovalOutcome[MadeT], pages: KindPages[MadeT]) -> str:
    """Where an operation stands, with what it made as its kind's pages show it."""
    made = "" if result.issue is None else pages.made(result.issue)
    return (
        f"<p>State: <strong>{escape(result.status)}</strong></p>{made}"
        f"<p>{escape(result.message)}</p>"
    )


def decision_forms(  # noqa: PLR0913 - each part of the forms is a keyword argument
    proposal: StoredOperation,
    principal: OperatorPrincipal,
    *,
    pages: KindPages[MadeT],
    approval_request_id: str,
    status: str,
    standing: ApprovalOutcome[MadeT] | None,
    objection: Exception | None,
) -> str:
    """What the operator can still do with the proposal, which depends on where it stands, with
    what is its kind's own as `pages` shows it.

    `standing` is shown once the proposal is no longer waiting for its first decision, and
    `objection` says why it cannot be approved, if something does.
    """
    action = _proposal_path(approval_request_id)
    approve, reject, body = "", "Reject", ""
    if status == "pending_approval":
        approve = (
            f'<button name="decision" value="approve">{escape(pages.approve_label)}</button> '
            if objection is None
            else message(str(objection))
        )
    if standing is not None:
        body = outcome(standing, pages)
    if status == "approved":
        reject = "Withdraw the approval"
        # Whether the gateway still tries to carry it out is the standing's to say: it never does
        # for one whose request holds what the rules refuse today.
        body += (
            "<h2>Withdraw the approval</h2><p>A withdrawal counts as a rejection, and is final: it "
            "closes the proposal's source case, as any rejection does.</p>"
        )
    if status in ("pending_approval", "approved"):
        body += _form(
            action,
            principal,
            f'<input type="hidden" name="request_hash" value="{escape(proposal.request_hash)}">'
            f"{justification(3)}{approve}"
            f'<button name="decision" value="reject">{reject}</button>',
        )
    if proposal.state in IN_FLIGHT_STATES:
        body += pages.settling(lambda to, content: _form(f"{action}/{to}", principal, content))
    return body
