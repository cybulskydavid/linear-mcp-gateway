"""The MCP boundary.

`server.py` authenticates, meters and redacts every call and puts the surface together; each tool,
resource and prompt has a module of its own, under `tools/`, `resources/` and `prompts/`. The audit
trail is no tool: the model has no use for it, and people read it from the spans or from
`GET /trace/{run_id}`.
"""
