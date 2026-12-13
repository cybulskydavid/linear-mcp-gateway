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


# The blank Braille pattern, which shows nothing though Python counts it as printable and Unicode
# does not list it below. Text of it alone reads as empty; among other text it is kept, as a space.
_BLANK_THOUGH_PRINTABLE = frozenset("\u2800")
# The embeddings, overrides and isolates, which can show text in another order than it is stored
# and sent in. The marks right-to-left text is written with, such as U+200F, are not among them.
_REORDERING = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
# The code points Unicode says display nothing, its Default_Ignorable_Code_Point property, the same
# in Unicode 15.0 and 18.0. Text that holds them can carry what the person reading it never sees:
# tag characters spell out ASCII a model reads, and a run of variation selectors encodes any bytes.
_SHOW_NOTHING = (
    (0x00AD, 0x00AD),
    (0x034F, 0x034F),
    (0x061C, 0x061C),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x206F),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0),
    (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)
# Of those, the ones writing needs: the joiners of Persian, the Indic scripts and emoji sequences,
# and the marks right-to-left text is written with.
_WRITING_NEEDS = frozenset("\u200c\u200d\u200e\u200f\u061c")
# A variation selector chooses how the character before it is drawn, so one is kept right after a
# character that shows something, and nowhere else.
_VARIATION_SELECTORS = ((0x180B, 0x180D), (0x180F, 0x180F), (0xFE00, 0xFE0F), (0xE0100, 0xE01EF))


def _within(character: str, ranges: tuple[tuple[int, int], ...]) -> bool:
    code = ord(character)
    return any(first <= code <= last for first, last in ranges)


def _visible(character: str) -> bool:
    """Whether a person reading the text sees the character."""
    return (
        character.isprintable()
        and not character.isspace()
        and character not in _BLANK_THOUGH_PRINTABLE
        and not _within(character, _SHOW_NOTHING)
    )


def _hides_nothing(text: str) -> bool:
    """Whether every character that shows nothing is one writing needs, where it needs it."""
    previous: str | None = None
    for character in text:
        if _within(character, _VARIATION_SELECTORS):
            if previous is None or not _visible(previous):
                return False
        elif _within(character, _SHOW_NOTHING) and character not in _WRITING_NEEDS:
            return False
        previous = character
    return True


def _with_something_to_read(text: str) -> str:
    """Refuse text a person would see as empty, spaces and characters that show nothing, text they
    could read in another order than it is written, text that holds what they cannot see, and text
    that cannot be stored."""
    if not any(_visible(character) for character in text):
        raise ValueError("must contain at least one visible character")
    if not _REORDERING.isdisjoint(text):
        raise ValueError("must not contain characters that change the direction of text")
    if not _hides_nothing(text):
        raise ValueError("must not contain characters that show nothing")
    return _storable(text)


def _on_one_line(text: str) -> str:
    """Refuse a line break of any kind, a trailing one included."""
    if text.splitlines() != [text]:
        raise ValueError("must be a single line")
    return text


STORABLE = AfterValidator(_storable)
READABLE = AfterValidator(_with_something_to_read)
SINGLE_LINE = AfterValidator(_on_one_line)
