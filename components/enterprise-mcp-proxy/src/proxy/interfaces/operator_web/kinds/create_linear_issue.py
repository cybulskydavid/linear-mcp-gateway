"""A creation of a Linear issue, as the operator's pages show it."""

from __future__ import annotations

from collections.abc import Mapping
from html import escape
from typing import Any

from proxy.core.settlement import ReconciliationOutcome
from proxy.integrations.linear.models import LinearIssue, priority_name
from proxy.interfaces.operator_web.views import FormFor, case, justification, shown
from proxy.operations.create_linear_issue.kind import describe_target
from proxy.persistence import StoredOperation


class CreationPages:
    """The creation's request, the issue it made, and how an operator settles one."""

    title = "Creating Linear issues"
    carried_out_label = "Issues created"
    approve_label = "Approve and create"

    def listed(self, request: Mapping[str, Any]) -> str:
        return str(request["title"])

    def details(self, proposal: StoredOperation, request: Mapping[str, Any]) -> str:
        priority = priority_name(request.get("priority", ""))
        return (
            f"<p><strong>{shown(str(request.get('title', '')))}</strong></p>"
            f"<pre>{shown(str(request.get('description', '')))}</pre>"
            "<table>"
            f"<tr><th>Priority</th><td>{escape(priority)}</td></tr>"
            f"<tr><th>Run</th><td>{escape(str(request.get('run_id', '')))}</td></tr>"
            f"<tr><th>Source case</th><td>{escape(case(request.get('source')))}</td></tr>"
            f"<tr><th>Creates in</th><td>{escape(describe_target(request))}</td></tr>"
            f"<tr><th>Proposed by</th><td>{escape(proposal.caller_id)}</td></tr>"
            f"<tr><th>Expires</th><td>{escape(str(proposal.expires_at))}</td></tr>"
            "</table>"
        )

    def made(self, made: LinearIssue) -> str:
        if made.url:
            return f'<p>Issue <a href="{escape(made.url)}">{escape(made.issue_id)}</a></p>'
        return f"<p>Issue {escape(made.issue_id)}</p>"

    def settled(self, result: ReconciliationOutcome) -> str:
        changed = "".join(f"<li>{escape(difference)}</li>" for difference in result.differences)
        return f"<p>The operation created {escape(result.issue_id)}, and is closed.</p>" + (
            f"<p>Changed since it was approved:</p><ul>{changed}</ul>" if changed else ""
        )

    def settling(self, form: FormFor) -> str:
        return (
            "<h2>Settle the outcome</h2>"
            "<p>The gateway looks the issue up in Linear by the id it gave it, or by the key you "
            "name. Nothing is created. An issue with another id is never taken for it: the rest "
            "can be copied.</p>"
            + form(
                "reconcile",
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
            "</p>" + form("close", f"{justification(2)}<button>Close without an issue</button>")
        )
