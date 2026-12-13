"""How a failure becomes an MCP error: a governance decision in its own words, anything else as
an opaque reference."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from functools import partial

from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.shared.exceptions import MCPError
from mcp.types import INTERNAL_ERROR, INVALID_PARAMS
from pydantic import ValidationError

from proxy.shared.errors import ProxyError

_logger = logging.getLogger(__name__)


def unexpected_error(exc: Exception) -> str:
    reference = uuid.uuid4().hex
    # The type, never the exception's own text and never a traceback: an adapter or HTTP error
    # quotes the request, and a request may carry a URL with a credential in it. The reference
    # correlates the caller's complaint with this line; the type says what kind of failure it
    # was. Anything more belongs in a log the caller cannot provoke.
    _logger.error(
        "MCP operation failed reference=%s exception_type=%s", reference, type(exc).__name__
    )
    return f"Operation failed. Inspect the proxy logs using reference {reference}."


_INVALID_ARGUMENTS = "Invalid arguments. Check the advertised schema."


@contextmanager
def _translated_errors(
    controlled: Callable[[str], Exception],
    unexpected: Callable[[str], Exception],
) -> Iterator[None]:
    """Render a failure in the vocabulary of one MCP path.

    A `ProxyError` is a governance decision whose message is written for the caller, so it is
    passed through unchanged. Anything else is a failure the proxy did not anticipate and becomes
    an opaque reference. The two are distinct types, so neither path has to read a status code to
    tell a decision apart from a defect.
    """
    try:
        yield
    except ProxyError as exc:
        raise controlled(str(exc)) from None
    except ValidationError:
        raise controlled(_INVALID_ARGUMENTS) from None
    except Exception as exc:  # noqa: BLE001 - anything else becomes a generic error
        raise unexpected(unexpected_error(exc)) from None


def operation_errors(
    error_type: type[ToolError] | type[ResourceError],
) -> AbstractContextManager[None]:
    """Errors for a tool or resource call, whose one exception type carries both kinds."""
    return _translated_errors(error_type, error_type)


def prompt_errors() -> AbstractContextManager[None]:
    """Errors for the prompt path, which preserves exactly one exception type.

    `Prompt.render` and `get_prompt` both re-raise `MCPError` untouched and rewrap everything
    else -- `ToolError` included -- into an opaque `ValueError` that the dispatcher logs with a
    traceback. Raising `MCPError` keeps the controlled message and the INFO-level logging that
    tools and resources already get.
    """
    return _translated_errors(partial(MCPError, INVALID_PARAMS), partial(MCPError, INTERNAL_ERROR))
