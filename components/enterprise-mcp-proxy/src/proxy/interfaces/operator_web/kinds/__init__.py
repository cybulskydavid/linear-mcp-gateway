"""What the operator's pages show of each kind of operation, by the name its operations are
stored under.

The pages are the same for every kind: who is asking, the queue, the lists, the forms and where
they lead. What an operation of a kind asks for and what it made are the kind's own, so each kind
has a module here (`views.KindPages`). The core carries an operation out without knowing how it is
shown.
"""

from __future__ import annotations

from typing import Any

from proxy.core.kinds import ByKind
from proxy.interfaces.operator_web.kinds.create_linear_issue import CreationPages
from proxy.interfaces.operator_web.views import KindPages
from proxy.operations.create_linear_issue import CreateLinearIssue

# Every kind the gateway carries out has its pages here (`tests/test_operation_kinds.py`).
KIND_PAGES: ByKind[KindPages[Any]] = ByKind({CreateLinearIssue.name: CreationPages()})
