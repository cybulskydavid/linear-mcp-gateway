"""Rules for the text the gateway takes in, whatever it means: Pydantic validators."""

from __future__ import annotations

from pydantic import AfterValidator


def _storable(text: str) -> str:
    """Refuse text PostgreSQL cannot hold: a NUL character, which neither `text` nor `jsonb` takes.

    Refused here, the caller is told what is wrong with it; written, it would fail the statement.
    """
    if "\x00" in text:
        raise ValueError("must not contain a NUL character")
    return text


# Characters Python counts as printable that show nothing: the Hangul fillers and the blank
# Braille pattern. Unicode may hold others.
_BLANK_THOUGH_PRINTABLE = frozenset("\u115f\u1160\u2800\u3164\uffa0")
# The embeddings, overrides and isolates, which can show text in another order than it is stored
# and sent in. The marks right-to-left text is written with, such as U+200F, are not among them.
_REORDERING = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def _with_something_to_read(text: str) -> str:
    """Refuse text a person would see as empty, spaces and characters that show nothing, text they
    could read in another order than it is written, and text that cannot be stored."""
    if not any(
        character.isprintable()
        and not character.isspace()
        and character not in _BLANK_THOUGH_PRINTABLE
        for character in text
    ):
        raise ValueError("must contain at least one visible character")
    if not _REORDERING.isdisjoint(text):
        raise ValueError("must not contain characters that change the direction of text")
    return _storable(text)


def _on_one_line(text: str) -> str:
    """Refuse a line break of any kind, a trailing one included."""
    if text.splitlines() != [text]:
        raise ValueError("must be a single line")
    return text


STORABLE = AfterValidator(_storable)
READABLE = AfterValidator(_with_something_to_read)
SINGLE_LINE = AfterValidator(_on_one_line)
