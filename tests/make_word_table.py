"""Writes src/search/characters.blood, the table that says what each character means for a word.

Run from the repository root:
    python3 -I tests/make_word_table.py > src/search/characters.blood

The table belongs to the rules with the name `pairs1`. Indexes in files were made with it, so it may never change under this name, not
even for a newer Unicode. This script stays to show where the numbers come from. It needs a Python with Unicode 17.0.
"""

import sys
import unicodedata

UNICODE = "17.0.0"
SIGN, LETTER, PAIR, ACCENT = "Sign", "Letter", "Pair", "Accent"

# The characters of Han, Hiragana, Katakana, Hangul, Thai, Lao, Khmer, and Burmese. What is no letter, digit, or mark there, such as
# the dot between two Katakana names, still parts words. Planes 2 and 3 are only for Han, also where Unicode has no character yet.
PAIRS = [
    (0x0E00, 0x0EFF), (0x1000, 0x109F), (0x1100, 0x11FF), (0x1780, 0x17FF), (0x3005, 0x3007), (0x3021, 0x3029), (0x3031, 0x3035),
    (0x3038, 0x303C), (0x3041, 0x3096), (0x309D, 0x309F), (0x30A1, 0x30FA), (0x30FC, 0x30FF), (0x3131, 0x318E), (0x31F0, 0x31FF),
    (0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xA960, 0xA97F), (0xA9E0, 0xA9FF), (0xAA60, 0xAA7F), (0xAC00, 0xD7FF), (0xF900, 0xFAFF),
    (0x116D0, 0x116FF), (0x1AFF0, 0x1B16F), (0x20000, 0x3FFFD),
]
# They only choose how the character before them looks.
SELECTORS = [(0x180B, 0x180D), (0x180F, 0x180F), (0xFE00, 0xFE0F), (0xE0100, 0xE01EF)]


def within(c, ranges):
    return any(first <= c <= last for first, last in ranges)


def is_accent(c):
    """A mark that joins the character before it, and that people leave out when they search: accents, the vowel points of Hebrew and
    Arabic, and the voice marks of Kana. The vowel signs of Hindi and its neighbors are not among them. They are part of the word."""
    joins = unicodedata.combining(chr(c))
    is_mark = unicodedata.category(chr(c)) == "Mn" and (joins in (1, 8) or 10 <= joins <= 36 or joins >= 200)
    return not within(c, PAIRS) and (is_mark or unicodedata.category(chr(c)) == "Me" or c == 0x34F or within(c, SELECTORS))


def folded(c):
    """The plain small letter for a character: É is e, and the full-width A is a."""
    while not is_accent(c):
        old = c
        parts = unicodedata.decomposition(chr(c)).split()
        if parts and parts[0] in ("<wide>", "<narrow>"):
            c = int(parts[1], 16)
        if not within(c, PAIRS):
            base = [part for part in unicodedata.normalize("NFD", chr(c)) if not is_accent(ord(part))]
            if len(base) == 1:
                c = ord(base[0])
            # σ and ς, or s and ſ, are one letter. Where that would give two letters, as for ß, only a capital becomes small.
            small = [text for text in (chr(c).casefold(), chr(c).lower()) if len(text) == 1]
            c = ord(small[0]) if small else c
        if c == old:
            break
    return c


def kind_of(c):
    if within(c, [(0x20000, 0x3FFFD)]):
        return PAIR
    if unicodedata.category(chr(c))[0] not in "LNM":
        return SIGN
    c = folded(c)
    return ACCENT if is_accent(c) else PAIR if within(c, PAIRS) else LETTER


def kinds():
    """(first character, kind) for each run of characters of the same kind. A place where Unicode has no character yet is like the ones
    before it, because a new character there will mostly be one more of these."""
    runs = [(0, SIGN)]
    for c in range(0x110000):
        is_free = unicodedata.category(chr(c)) == "Cn" and c < 0x20000
        if not is_free and runs[-1][1] != kind_of(c):
            runs.append((c, kind_of(c)))
    return runs


def folds():
    """(first, last, step, distance) for runs of characters that have the same distance to their plain letters."""
    changed = [(c, folded(c) - c) for c in range(0x110000) if kind_of(c) != SIGN and folded(c) != c]
    runs, i = [], 0
    while i < len(changed):
        best = (1, 1)
        for step in (1, 2):
            count = 1
            while i + count < len(changed) and changed[i + count] == (changed[i][0] + count * step, changed[i][1]):
                count += 1
            best = max(best, (count, -step))
        count, step = best[0], abs(best[1])
        runs.append((changed[i][0], changed[i][0] + (count - 1) * step, step, changed[i][1]))
        i += count
    return runs


def joins():
    """(first, second, both) for Kana with a voice mark behind it."""
    found = []
    for c in range(0x3041, 0x3100):
        parts = unicodedata.decomposition(chr(c)).split()
        if len(parts) == 2 and parts[0][0] != "<":
            found.append((int(parts[0], 16), int(parts[1], 16), c))
    return sorted(found)


def lines(items):
    text, line = "", "   "
    for item in items:
        if len(line) + len(item) + 2 > 150:
            text += line + "\n"
            line = "   "
        line += f" {item},"
    return text + line


def main():
    if unicodedata.unidata_version != UNICODE:
        sys.exit(f"This needs a Python with Unicode {UNICODE}, but this one has {unicodedata.unidata_version}.")
    k, f, j = kinds(), folds(), joins()
    print(f"""namespace bqlite

// What each character means for a word, by the rules `pairs1`. See cut.blood.
//
// tests/make_word_table.py made this file from Unicode {UNICODE}. It may not change: see `CUT_RULES`.

@derive(Copy, Eq)
enum CharacterKind {{
    /// It parts words.
    Sign,
    Letter,
    /// A character of a script without spaces.
    Pair,
    /// It belongs to the character before it, and the word is written without it.
    Accent,
}}

/// From each of these characters on, all have this kind, up to the next one here.
const KINDS: [(u32, CharacterKind); {len(k)}] = [
{lines(f"(0x{c:X}, .{kind})" for c, kind in k)}
]

/// The first and the last of some characters, the step between them, and the distance to the characters that stand for them in a word.
const FOLDS: [(u32, u32, u32, i32); {len(f)}] = [
{lines(f"(0x{first:X}, 0x{last:X}, {step}, {distance})" for first, last, step, distance in f)}
]

/// A Kana, the voice mark behind it, and the character that is both.
const VOICED: [(u32, u32, u32); {len(j)}] = [
{lines(f"(0x{a:X}, 0x{b:X}, 0x{c:X})" for a, b, c in j)}
]""")


if __name__ == "__main__":
    main()
