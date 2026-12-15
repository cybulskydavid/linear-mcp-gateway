"""Enterprise MCP proxy package."""

from importlib.metadata import version

# The release, as the package was installed: one number for the package, the HTTP API and the MCP
# server, set in `pyproject.toml` alone.
__version__ = version("enterprise-mcp-proxy")
