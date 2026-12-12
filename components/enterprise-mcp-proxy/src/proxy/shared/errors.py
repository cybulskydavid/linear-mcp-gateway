"""The base of the failures a caller can provoke.

Every message under `ProxyError` is written for the caller and is safe to return unredacted.
Anything the gateway did not anticipate is deliberately not a `ProxyError`, so a boundary can tell
the two apart without inspecting a status code, and report the unanticipated failure as an opaque
reference instead.

Every such failure is either a direct subclass of `ProxyError` or descends from one. The HTTP
boundary maps exactly the direct subclasses, so a new failure placed under one of them is rendered
correctly without touching the mapping. Each failure is defined by the package that raises it.
"""

from __future__ import annotations


class ProxyError(Exception):
    """Base for every governance failure a caller can provoke."""
