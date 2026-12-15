"""Stable issue identity and description used to reconcile persisted operations."""

import hashlib
import re
from uuid import UUID


def derived_issue_id(seed: str) -> str:
    """An issue id that is always the same for the same seed.

    Linear's `IssueCreateInput.id` takes "the identifier in UUID v4 format", `issue(id:)` finds an
    issue by that UUID, and a second creation with an id Linear holds is refused. An id derived
    from what the creation is for is known before the call and after a crash alike, so the issue
    can be looked up rather than searched for. The bytes are a digest, with the version and
    variant bits set so the value is a well-formed v4 UUID.
    """
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    return str(UUID(bytes=digest[:16], version=4))


def operation_marker(idempotency_key: str) -> str:
    """The line in an issue's description that says which operation created it."""
    return f"MCP operation: {hashlib.sha256(idempotency_key.encode('utf-8')).hexdigest()}"


def operation_description(description: str, idempotency_key: str) -> str:
    return f"{description}\n\n{operation_marker(idempotency_key)}"


# Linear rewrites the markdown it stores: `-` bullets become `*`, blank lines are added, and a bare
# URL becomes a link to itself. None of that changes what the text says.
_SELF_LINK = re.compile(r"\[([^\]\n]+)\]\(<?\1>?\)")
_BULLET = re.compile(r"^(\s*)[-*+] ", re.M)
_BLANK_LINES = re.compile(r"\n{2,}")


def _normalized_markdown(text: str) -> str:
    text = _SELF_LINK.sub(r"\1", text.replace("\r\n", "\n"))
    text = _BULLET.sub(r"\1* ", text)
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    return _BLANK_LINES.sub("\n", text).strip()


def same_description(stored: str | None, sent: str) -> bool:
    """Whether a description Linear stored says what was sent, its markdown formatting aside."""
    return stored is not None and _normalized_markdown(stored) == _normalized_markdown(sent)
