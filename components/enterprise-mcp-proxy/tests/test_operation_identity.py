"""How the gateway recognises the description of an issue it created."""

from __future__ import annotations

import pytest

from proxy.integrations.linear.operation_identity import operation_description, same_description

KEY = "operation-key"
SENT = operation_description(
    "Checkout fails.\n\n- first seen: 10:00\n* error rate: 12%\n\nhttps://status.example.com/1",
    KEY,
)


def test_linear_formatting_is_the_same_description() -> None:
    """Compares what was sent with how a real Linear team stored it on 2026-12-06: `*` bullets,
    extra blank lines, and a bare URL turned into a link to itself. They are the same."""
    url = "https://status.example.com/1"
    stored = operation_description(
        f"Checkout fails.\n\n* first seen: 10:00\n\n\n* error rate: 12%\n\n[{url}](<{url}>)", KEY
    )
    assert same_description(stored, SENT)


@pytest.mark.parametrize(
    "stored",
    [
        None,
        SENT.replace("12%", "15%"),
        SENT.replace("[", "").replace("https://status.example.com/1", "[a](https://evil.example)"),
        SENT.replace("- first", "first"),
        operation_description("Checkout fails.", "another-key"),
    ],
    ids=["none", "words-changed", "link-to-elsewhere", "bullet-removed", "another-operation"],
)
def test_changed_words_are_another_description(stored: str | None) -> None:
    """Changes a number, links the URL elsewhere, drops a bullet, or takes another operation's
    marker. None of them is the description that was sent."""
    assert not same_description(stored, SENT)
