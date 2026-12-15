"""Rules for the text the gateway takes in, whatever it means: Pydantic validators."""

from __future__ import annotations

import bisect
import re
import sys
import unicodedata
from collections.abc import Callable

from pydantic import AfterValidator

# What the rules for readable text ask, as a schema tells a caller.
READABLE_TEXT = (
    "Readable text: no control character but a tab or a line break, no private-use or reordering "
    "character, and a character that shows nothing, such as a variation selector, a joiner or a "
    "direction mark, only where writing uses it: in an emoji, an Indic conjunct, Arabic-script or "
    "right-to-left text, or a variant Unicode lists."
)


def _storable(text: str) -> str:
    """Refuse text PostgreSQL cannot hold: a NUL character, which neither `text` nor `jsonb` takes.

    Refused here, the caller is told what is wrong with it; written, it would fail the statement.
    """
    if "\x00" in text:
        raise ValueError("must not contain a NUL character")
    return text


def _ranges(listed: str) -> tuple[tuple[int, int], ...]:
    """Code point ranges written in hexadecimal as `XXXX` or `XXXX-YYYY`, apart by white space, in
    order, for `_within` to search by halves."""
    found = []
    for item in listed.split():
        first, _, last = item.partition("-")
        found.append((int(first, 16), int(last or first, 16)))
    return tuple(sorted(found))


def _one_of(ranges: tuple[tuple[int, int], ...]) -> re.Pattern[str]:
    """A pattern of one character within `ranges`."""
    return re.compile(
        "[" + "".join(f"\\U{first:08x}-\\U{last:08x}" for first, last in ranges) + "]"
    )


# The blank Braille pattern, which shows nothing though Python counts it as printable and Unicode
# does not list it below. Text of it alone reads as empty; among other text it is kept, as a space.
_BLANK_THOUGH_PRINTABLE = frozenset("\u2800")
# The embeddings, overrides and isolates, which can show text in another order than it is stored
# and sent in. The marks right-to-left text is written with, such as U+200F, are not among them.
_REORDERING = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
# The code points Unicode says display nothing, its Default_Ignorable_Code_Point property, the same
# in Unicode 15.0 and 18.0. Text that holds them can carry what the person reading it never sees:
# tag characters spell out ASCII a model reads, and a run of variation selectors encodes any bytes.
_SHOW_NOTHING = _ranges("""
    00AD 034F 061C 115F-1160 17B4-17B5 180B-180F 200B-200F 202A-202E 2060-206F 3164 FE00-FE0F
    FEFF FFA0 FFF0-FFF8 1BCA0-1BCA3 1D173-1D17A E0000-E0FFF
""")
_SHOWS_NOTHING = _one_of(_SHOW_NOTHING)
# The control characters but the tab, the line feed and the carriage return; the private-use ones,
# whose look is up to the reader's fonts; the noncharacters; and the interlinear annotation
# characters, which can hide the text between them.
_UNSHOWABLE = _one_of(
    (
        *_ranges("0000-0008 000B-000C 000E-001F 007F-009F E000-F8FF F0000-10FFFF FDD0-FDEF"),
        *((plane + 0xFFFE, plane + 0xFFFF) for plane in range(0, 0xF0000, 0x10000)),
        (0xFFF9, 0xFFFB),
    )
)
# A variation selector chooses how the character before it is drawn.
_VARIATION_SELECTORS = _ranges("180B-180D 180F FE00-FE0F E0100-E01EF")
_ZWNJ, _ZWJ, _MONGOLIAN_VOWEL_SEPARATOR = "\u200c", "\u200d", "\u180e"
# The pictographs: Unicode 18.0's Extended_Pictographic, as emoji-data.txt lists it. A zero-width
# joiner between two makes them one emoji, by rule GB11 of Unicode's text segmentation (UAX #29).
# Every emoji Unicode 15.0 and 18.0 list has nothing between the first and the joiner but U+FE0F or
# a skin tone. Unicode 18.0 took symbols no emoji uses out of the property, such as chess and
# playing-card symbols: it holds 2,830 code points of the 3,537 it held in 15.0.
_PICTOGRAPHS = _ranges("""
    00A9 00AE 203C 2049 2122 2139 2194-2199 21A9-21AA 231A-231B 2328 23CF 23E9-23F3 23F8-23FA 24C2
    25AA-25AB 25B6 25C0 25FB-25FE 2600-2604 260E 2611 2614-2615 2618 261D 2620 2622-2623 2626 262A
    262E-262F 2638-263A 2640 2642 2648-2653 265F-2660 2663 2665-2666 2668 267B 267E-267F 2692-2697
    2699 269B-269C 26A0-26A1 26A7 26AA-26AB 26B0-26B1 26BD-26BE 26C4-26C5 26C8 26CE-26CF 26D1
    26D3-26D4 26E9-26EA 26F0-26F5 26F7-26FA 26FD 2702 2705 2708-270D 270F 2712 2714 2716 271D 2721
    2728 2733-2734 2744 2747 274C 274E 2753-2755 2757 2763-2764 2795-2797 27A1 27B0 27BF 2934-2935
    2B05-2B07 2B1B-2B1C 2B50 2B55 3030 303D 3297 3299 1F004 1F02C-1F02F 1F094-1F09F 1F0AF-1F0B0
    1F0C0 1F0CF-1F0D0 1F0F6-1F0FF 1F170-1F171 1F17E-1F17F 1F18E 1F191-1F19A 1F1AF-1F1E5 1F201-1F20F
    1F21A 1F22F 1F232-1F23A 1F23C-1F23F 1F249-1F25F 1F266-1F321 1F324-1F393 1F396-1F397 1F399-1F39B
    1F39E-1F3F0 1F3F3-1F3F5 1F3F7-1F3FA 1F400-1F4FD 1F4FF-1F53D 1F549-1F54E 1F550-1F567 1F56F-1F570
    1F573-1F57A 1F587 1F58A-1F58D 1F590 1F595-1F596 1F5A4-1F5A5 1F5A8 1F5B1-1F5B2 1F5BC 1F5C2-1F5C4
    1F5D1-1F5D3 1F5DC-1F5DE 1F5E1 1F5E3 1F5E8 1F5EF 1F5F3 1F5FA-1F64F 1F680-1F6C5 1F6CB-1F6D2
    1F6D5-1F6E5 1F6E9 1F6EB-1F6F0 1F6F3-1F6FF 1F7DC-1F7F0 1F80C-1F80F 1F848-1F84F 1F85A-1F85F
    1F888-1F88F 1F8AE-1F8AF 1F8BC-1F8BF 1F8C2-1F8CF 1F8D9-1F8FF 1F90C-1F93A 1F93C-1F945 1F947-1F9FF
    1FA58-1FA5F 1FA6E-1FAFF 1FC00-1FFFD
""")
# The skin tones, Unicode's Emoji_Modifier characters, the same from 15.0 to 18.0.
_SKIN_TONES = _ranges("1F3FB-1F3FF")
# The marks right-to-left text is written with: LRM, RLM and ALM.
_MARKS = frozenset("\u200e\u200f\u061c")
_STRONG = frozenset(("L", "R", "AL"))
_RIGHT_TO_LEFT = frozenset(("R", "AL"))
_VIRAMA = 9  # the canonical combining class of a virama, whose conjuncts joiners shape


def _within(character: str, ranges: tuple[tuple[int, int], ...]) -> bool:
    """Whether the character is in one of `ranges`, which are in order and do not overlap: the last
    range that starts at or before it holds it, or none does. Found by halves, since a text can ask
    this of each of thousands of joiners and selectors, in tables of up to 179 ranges."""
    code = ord(character)
    at = bisect.bisect_right(ranges, (code, sys.maxunicode))
    return at > 0 and code <= ranges[at - 1][1]


def _named(*prefixes: str) -> Callable[[str], bool]:
    return lambda character: unicodedata.name(character, "").startswith(prefixes)


_MONGOLIAN_LETTER = _named("MONGOLIAN LETTER")
# The characters Unicode gives a text and an emoji form, with U+FE0E and U+FE0F.
_EMOJI_FORMS = _ranges("""
    0023 002A 0030-0039 00A9 00AE 203C 2049 2122 2139 2194-2199 21A9-21AA 231A-231B 2328 23CF
    23E9-23EA 23ED-23EF 23F1-23F3 23F8-23FA 24C2 25AA-25AB 25B6 25C0 25FB-25FE 2600-2604 260E
    2611 2614-2615 2618 261D 2620 2622-2623 2626 262A 262E-262F 2638-263A 2640 2642 2648-2653
    265F-2660 2663 2665-2666 2668 267B 267E-267F 2692-2697 2699 269B-269C 26A0-26A1 26A7
    26AA-26AB 26B0-26B1 26BD-26BE 26C4-26C5 26C8 26CF 26D1 26D3-26D4 26E9-26EA 26F0-26F5
    26F7-26FA 26FD 2702 2708-2709 270C-270D 270F 2712 2714 2716 271D 2721 2733-2734 2744 2747
    2753 2757 2763-2764 27A1 2934-2935 2B05-2B07 2B1B-2B1C 2B50 2B55 3030 303D 3297 3299 1F004
    1F170-1F171 1F17E-1F17F 1F202 1F21A 1F22F 1F237 1F30D-1F30F 1F315 1F31C 1F321 1F324-1F32C
    1F336 1F378 1F37D 1F393 1F396-1F397 1F399-1F39B 1F39E-1F39F 1F3A7 1F3AC-1F3AE 1F3C2 1F3C4
    1F3C6 1F3CA-1F3CE 1F3D4-1F3E0 1F3ED 1F3F3 1F3F5 1F3F7 1F408 1F415 1F41F 1F426 1F43F
    1F441-1F442 1F446-1F449 1F44D-1F44E 1F453 1F46A 1F47D 1F4A3 1F4B0 1F4B3 1F4BB 1F4BF 1F4CB
    1F4DA 1F4DF 1F4E4-1F4E6 1F4EA-1F4ED 1F4F7 1F4F9-1F4FB 1F4FD 1F508 1F50D 1F512-1F513
    1F549-1F54A 1F550-1F567 1F56F-1F570 1F573-1F579 1F587 1F58A-1F58D 1F590 1F5A5 1F5A8
    1F5B1-1F5B2 1F5BC 1F5C2-1F5C4 1F5D1-1F5D3 1F5DC-1F5DE 1F5E1 1F5E3 1F5E8 1F5EF 1F5F3 1F5FA
    1F610 1F687 1F68D 1F691 1F694 1F698 1F6AD 1F6B2 1F6B9-1F6BA 1F6BC 1F6CB 1F6CD-1F6CF
    1F6E0-1F6E5 1F6E9 1F6F0 1F6F3
""")
# The other characters Unicode gives a variant with U+FE00, and with U+FE01.
_VARIANTS_FE00 = _ranges("""
    0030 1000 1002 1004 1010-1011 1015 1019-101A 101C-101D 1022 1031 1075 1078 107A 1080 210B
    2110 2112 211B 212C 2130-2131 2133 2205 2229-222A 2268-2269 2272-2273 228A-228B 2293-2295
    2297 229C 22DA-22DB 2A3C-2A3D 2A9D-2A9E 2AAC-2AAD 2ACB-2ACC 3001-3002 A856 A85C A85E-A860
    A868 AA60-AA66 AA6B-AA6C AA6F AA7A FF01 FF0C FF0E FF10 FF1A-FF1B FF1F 10AC5-10AC6
    10AD6-10AD7 10AE1 1D49C 1D49E-1D49F 1D4A2 1D4A5-1D4A6 1D4A9-1D4AC 1D4AE-1D4B5
""")
_VARIANTS_FE01 = _ranges("""
    210B 2110 2112 211B 212C 2130-2131 2133 3001-3002 FF01 FF0C FF0E FF1A-FF1B FF1F 1D49C
    1D49E-1D49F 1D4A2 1D4A5-1D4A6 1D4A9-1D4AC 1D4AE-1D4B5
""")
# The variation sequences Unicode defines, as each selector and what it may follow: those
# StandardizedVariants.txt and emoji-variation-sequences.txt list in Unicode 15.0, which Python 3.12
# has. Ideographs, Egyptian hieroglyphs and Mongolian letters are told by name: the Ideographic
# Variation Database registers sequences for thousands of ideographs.
_SEQUENCES: tuple[tuple[int, int, Callable[[str], bool]], ...] = (
    (0xFE0E, 0xFE0F, lambda character: _within(character, _EMOJI_FORMS)),
    (0xFE00, 0xFE00, lambda character: _within(character, _VARIANTS_FE00)),
    (0xFE01, 0xFE01, lambda character: _within(character, _VARIANTS_FE01)),
    (0xFE00, 0xFE02, _named("CJK UNIFIED IDEOGRAPH", "EGYPTIAN HIEROGLYPH")),
    (0xE0100, 0xE01EF, _named("CJK UNIFIED IDEOGRAPH")),
    (0x180B, 0x180D, _MONGOLIAN_LETTER),
)


def _visible(character: str) -> bool:
    """Whether a person reading the text sees the character."""
    return (
        character.isprintable()
        and not character.isspace()
        and character not in _BLANK_THOUGH_PRINTABLE
        and not _within(character, _SHOW_NOTHING)
    )


def _category(character: str | None) -> str:
    return unicodedata.category(character) if character else ""


def _direction(character: str | None) -> str:
    return unicodedata.bidirectional(character) if character else ""


def _varies(text: str, at: int) -> bool:
    """Whether the variation selector at `at` follows a character Unicode gives that variant."""
    code = ord(text[at])
    return at > 0 and any(
        first <= code <= last and takes(text[at - 1]) for first, last, takes in _SEQUENCES
    )


def _after_a_pictograph(text: str, at: int) -> bool:
    """Whether a pictograph stands before `at`, with nothing between them but its emoji
    presentation selector or a skin tone."""
    base = at - 1
    while base >= 0 and (text[base] == "\ufe0f" or _within(text[base], _SKIN_TONES)):
        base -= 1
    return base >= 0 and _within(text[base], _PICTOGRAPHS)


def _joins(text: str, at: int) -> bool:
    """Whether the joiner at `at` stands where writing uses it: beside a virama, whose conjunct it
    shapes; between letters of an Arabic-type script, whose joining it keeps or breaks, a ZWJ also
    beside one; ZWJ between two pictographs, which it makes one emoji."""
    before = text[at - 1] if at else None
    after = text[at + 1] if at + 1 < len(text) else None
    if any(near is not None and unicodedata.combining(near) == _VIRAMA for near in (before, after)):
        return True
    letter = at - 1
    while letter >= 0 and _category(text[letter]) in ("Mn", "Me"):
        letter -= 1
    arabic = [_direction(text[letter] if letter >= 0 else None) == "AL", _direction(after) == "AL"]
    if text[at] == _ZWNJ:
        return all(arabic)
    if any(arabic):
        return True
    return after is not None and _within(after, _PICTOGRAPHS) and _after_a_pictograph(text, at)


def _separates(text: str, at: int) -> bool:
    """Whether the Mongolian vowel separator at `at` stands between a Mongolian letter and the
    final A or E it sets apart."""
    return (
        0 < at < len(text) - 1
        and _MONGOLIAN_LETTER(text[at - 1])
        and text[at + 1] in "\u1820\u1821"
    )


def _strong_around(text: str) -> tuple[list[str], list[str]]:
    """For each position, the direction of the nearest letter with one before it and after it, in
    its paragraph and passing over what shows nothing: L, R, AL, or "" where there is none."""
    unseen = {found.start() for found in _SHOWS_NOTHING.finditer(text)}
    directions = ["" if at in unseen else _direction(c) for at, c in enumerate(text)]
    before, after = [""] * len(text), [""] * len(text)
    for positions, nearest in ((range(len(text)), before), (range(len(text) - 1, -1, -1), after)):
        last = ""
        for at in positions:
            nearest[at] = last
            if directions[at] == "B":
                last = ""
            elif directions[at] in _STRONG:
                last = directions[at]
    return before, after


def _orders(text: str, at: int, around: tuple[list[str], list[str]]) -> bool:
    """Whether the mark at `at` stands where it can change the order text is shown in: beside a
    character with no direction of its own or an end of the text, by right-to-left writing, and
    not beside another mark."""
    before = text[at - 1] if at else None
    after = text[at + 1] if at + 1 < len(text) else None
    if before in _MARKS or after in _MARKS:
        return False
    beside_neutral = any(_direction(character) not in _STRONG for character in (before, after))
    return beside_neutral and not _RIGHT_TO_LEFT.isdisjoint((around[0][at], around[1][at]))


def _hidden(text: str) -> list[int]:
    """Where `text` holds a character that shows nothing, where writing does not use it."""
    around = None if _MARKS.isdisjoint(text) else _strong_around(text)
    hidden = []
    for found in _SHOWS_NOTHING.finditer(text):
        at, character = found.start(), found.group()
        if _within(character, _VARIATION_SELECTORS):
            needed = _varies(text, at)
        elif character in (_ZWJ, _ZWNJ):
            needed = _joins(text, at)
        elif character == _MONGOLIAN_VOWEL_SEPARATOR:
            needed = _separates(text, at)
        else:
            needed = around is not None and character in _MARKS and _orders(text, at, around)
        if not needed:
            hidden.append(at)
    return hidden


def refused_at(text: str) -> list[int]:
    """Where `text` holds a character the rules for readable text refuse: a control or private-use
    character, or one that shows nothing where writing does not use it, those that reorder text
    included. The operator's pages mark each, so that text stored before a rule refused it is seen
    in full."""
    unshowable = (found.start() for found in _UNSHOWABLE.finditer(text))
    return sorted({*_hidden(text), *unshowable})


def _with_something_to_read(text: str) -> str:
    """Refuse text that cannot be stored, text a person would see as empty, spaces and characters
    that show nothing, text they could read in another order than it is written, and text that
    holds what they cannot see."""
    _storable(text)
    if not any(_visible(character) for character in text):
        raise ValueError("must contain at least one visible character")
    if not _REORDERING.isdisjoint(text):
        raise ValueError("must not contain characters that change the direction of text")
    if _UNSHOWABLE.search(text):
        raise ValueError("must not contain control or private-use characters")
    if _hidden(text):
        raise ValueError("must not contain characters that show nothing where writing needs none")
    return text


def _on_one_line(text: str) -> str:
    """Refuse a line break of any kind, a trailing one included."""
    if text.splitlines() != [text]:
        raise ValueError("must be a single line")
    return text


STORABLE = AfterValidator(_storable)
READABLE = AfterValidator(_with_something_to_read)
SINGLE_LINE = AfterValidator(_on_one_line)
