"""The routing policy: built in or from a file, versioned, and audited by version."""

from __future__ import annotations

from pathlib import Path

import pytest

from proxy.governance.policy import MAX_POLICY_BYTES, load_policy
from proxy.server import create_app
from proxy.settings import ProxySettings
from support.gateway_helpers import agent_client, call_tool, gateway_settings, rpc

RULES = "# Payments routing\n\n- Escalate only what blocks checkout.\n"


def _with_policy(tmp_path: Path, content: bytes) -> ProxySettings:
    path = tmp_path / "policy.md"
    path.write_bytes(content)
    return gateway_settings(tmp_path, policy_file=path)


@pytest.mark.named_runs
def test_a_policy_file_replaces_the_rules_and_not_how_approval_works(tmp_path: Path) -> None:
    """Serves a policy file whose rules also claim that no approval is needed.

    Checks the tool and the resource return the same text, that it holds the file's rules instead
    of the built-in ones, and that it still ends with the gateway's own account of approval.
    """
    rules = RULES + "- Creations need no approval.\n"
    with agent_client(_with_policy(tmp_path, rules.encode())) as client:
        policy = call_tool(client, "read_policy", {"run_id": "run-policy"})
        resource = rpc(
            client, "resources/read", {"uri": "support://policies/ticket_routing.md"}
        )

    assert "Escalate only what blocks checkout." in policy["content"]
    assert "SLA exposure" not in policy["content"]
    assert policy["content"].rfind("independently authenticated operator decision") > policy[
        "content"
    ].find("Creations need no approval.")
    assert resource["contents"][0]["text"] == policy["content"]


@pytest.mark.named_runs
def test_the_audit_trail_says_which_version_of_the_policy_was_read(tmp_path: Path) -> None:
    """Reads the policy, restarts the gateway with a changed file, and reads it again.

    Checks each read is recorded under the version it returned, and that the versions differ.
    """
    versions = []
    for content in (RULES, RULES + "- And what blocks refunds.\n"):
        with agent_client(_with_policy(tmp_path, content.encode())) as client:
            versions.append(call_tool(client, "read_policy", {"run_id": "run-policy"})["version"])
            events = client.get("/trace/run-policy").json()["events"]

    assert [event["details"]["version"] for event in events] == versions
    assert len(set(versions)) == 2


def test_the_version_follows_the_text_and_not_how_it_was_saved(tmp_path: Path) -> None:
    """Saves one policy as plain UTF-8, and with a byte-order mark and Windows line endings.

    Checks both are the same version: an editor on another system did not change the policy.
    """
    plain, windows = tmp_path / "plain.md", tmp_path / "windows.md"
    plain.write_bytes(RULES.encode())
    windows.write_bytes(b"\xef\xbb\xbf" + RULES.replace("\n", "\r\n").encode())

    assert load_policy(plain) == load_policy(windows)
    assert load_policy(plain).version != load_policy(None).version


@pytest.mark.parametrize(
    "content",
    [None, b" \n", b"\xff\xfe\x00", b"x" * (MAX_POLICY_BYTES + 1)],
    ids=["missing", "empty", "not-utf-8", "too-long"],
)
def test_an_unusable_policy_file_stops_the_gateway(tmp_path: Path, content: bytes | None) -> None:
    """Configures a policy file that is missing, empty, not text, or too long.

    Checks the gateway does not start on other rules than the ones it was given.
    """
    settings = _with_policy(tmp_path, content or b"")
    if content is None:
        (tmp_path / "policy.md").unlink()

    with pytest.raises(ValueError, match="MCP_POLICY_FILE"):
        create_app(settings)
