"""What the server's access log may show of a request."""

from __future__ import annotations

import logging

# The sign-in callback's query holds the authorization code and the state that redeem a sign-in.
# Neither is any use to someone reading the log, and the code is a credential until it is spent.
_PATHS_WITHOUT_QUERY = frozenset({"/operator/callback"})
_ACCESS_LOGGER = "uvicorn.access"


class _QueryRedaction(logging.Filter):
    """Drops the query from an access log line for a path whose query is a credential.

    Uvicorn logs a request as `client - "METHOD path?query HTTP/version" status`, the path and
    query being the third argument.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):  # noqa: PLR2004 - uvicorn's access log passes the path third
            path, separator, _ = args[2].partition("?")
            if separator and path in _PATHS_WITHOUT_QUERY:
                record.args = (*args[:2], path, *args[3:])
        return True


def redact_access_log() -> None:
    """Keep the sign-in callback's code and state out of the server's access log. Idempotent."""
    logger = logging.getLogger(_ACCESS_LOGGER)
    if not any(isinstance(existing, _QueryRedaction) for existing in logger.filters):
        logger.addFilter(_QueryRedaction())
