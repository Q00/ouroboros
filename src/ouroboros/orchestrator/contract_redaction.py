"""Shared redaction for harness-owned verifier values."""

from __future__ import annotations

import bisect
from collections.abc import Callable, Iterable, Sequence
from enum import Enum
import functools
import html
from html.entities import html5
import itertools
import json
import re
import shlex
import string
import unicodedata


def hidden_contract_variants(values: Iterable[str | None]) -> tuple[str, ...]:
    """Return longest-first raw, quoted, and escaped hidden values."""

    variants: set[str] = set()
    for hidden in values:
        if not hidden:
            continue
        json_quoted = json.dumps(hidden, ensure_ascii=False)
        variants.update(
            {
                hidden,
                repr(hidden),
                shlex.quote(hidden),
                json_quoted,
                json_quoted[1:-1],
            }
        )
    return tuple(
        sorted((value for value in variants if value), key=lambda value: (-len(value), value))
    )


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;:]*m")
_OSC_ESCAPE_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ESCAPED_TERMINAL_CONTROL_RE = re.compile(
    r"(?ix)(?:"
    r"\\(?:x(?:1b|08|9[08bef])|u(?:001b|0008|009[08bef])|U(?:0000001b|00000008|0000009[08bef])|0(?:33|10)|e|b)"
    r"|\\?\^\["
    r")"
)
_ESCAPED_WHITESPACE_RE = re.compile(
    r"(?ix)\\(?:n|r|t|f|v|x0[9ad]|u000[9ad]|U0000000[9ad]|0(?:11|12|15))"
)
_ESCAPED_ESCAPE_RE = re.compile(r"(?i)\\(?:x1b|u001b|U0000001b|033)")
_ESCAPED_UNICODE_RE = re.compile(
    r"\\(?:[xX](?P<byte>[0-9a-fA-F]{2})|u(?P<short>[0-9a-fA-F]{4})|U(?P<long>[0-9a-fA-F]{8}))"
)
_ESCAPED_SURROGATE_PAIR_RE = re.compile(
    r"\\u(?P<high>[dD][89aAbB][0-9a-fA-F]{2})\\u(?P<low>[dD][c-fC-F][0-9a-fA-F]{2})"
)
_NUMERIC_ENTITY_RE = re.compile(r"&#(?:(?P<decimal>\d+)|[xX](?P<hex>[0-9a-fA-F]+));?")
_NAMED_ENTITY_RE = re.compile(r"&([a-zA-Z][a-zA-Z0-9]{1,31};?)")
_ESCAPED_BYTE_RUN_RE = re.compile(r"(?:\\[xX][0-9a-fA-F]{2})+")
_ESCAPED_OCTAL_RUN_RE = re.compile(r"(?:\\[0-7]{1,3})+")
_PERCENT_BYTE_RUN_RE = re.compile(r"(?:%[0-9a-fA-F]{2})+")
_LINE_PREFIX_RE = re.compile(r"(?m)^[ \t]*(?:[EIWF][ \t]+|[+>~-][ \t]?)")
_LINE_PREFIX_RUN_RE = re.compile(r"(?m)^(?:[^\S\n]*(?:[EIWFeiwf][^\S\n]+|[+>~-][^\S\n]?))+")
# Everything ``str.splitlines`` ends a line at.
_LINE_BREAK_RE = re.compile("\r\n?|[\v\f\x1c-\x1e\x85\u2028\u2029]")
_STYLE = r"(?:\x1b\[[0-9;:]*m)"
_CUT_ENCODING = (
    # A character that needs more digits, or its end.
    r"(\\(?:[xX][0-9a-fA-F]?|u[0-9a-fA-F]{0,3}|U[0-9a-fA-F]{0,7}|[0-7]{0,2})|%[0-9a-fA-F]?"
    r"|&(?:#[xX][0-9a-fA-F]*|#\d*|[a-zA-Z][a-zA-Z0-9]{0,31})?"
    # The first bytes of a character that takes several, or half a surrogate pair.
    r"|%[c-fC-F89abAB][0-9a-fA-F]|\\[xX][c-fC-F89abAB][0-9a-fA-F]|\\[23][0-7]{2}"
    r"|\\u[dD][89abAB][0-9a-fA-F]{2})"
)
_LINE_BREAK = r"(?:\r\n?|[\n\v\f\x1c-\x1e\x85\u2028\u2029])"
# What stands between the parts of an encoded character that was cut: styling, or a
# break with the indentation of the next line, and then possibly line prefixes.
_CUT_RE = re.compile(
    rf"{_CUT_ENCODING}(?:(?:{_STYLE}|[\ue010-\ue033])*(?P<break>{_LINE_BREAK})(?:{_STYLE}|\s)*|{_STYLE}+)"
)
_CUT_PREFIX_RE = re.compile(rf"(?:[EIWFeiwf](?={_STYLE}*[ \t])|[+>~-])(?:{_STYLE}|\s)*")
_CUT_SPACE_RE = re.compile(rf"(?:{_STYLE}|\s)*")
_CUT_STYLE_RE = re.compile(rf"{_STYLE}+")
_LETTER_PREFIXES = frozenset("EIWFeiwf")
_SIGN_PREFIXES = frozenset("+>~-")
_CUT_AGAIN_RE = re.compile(rf"{_CUT_ENCODING}(?:{_STYLE}|{_LINE_BREAK})")
_WHOLE_ENCODING_RE = re.compile(
    # ``\u`` in capitals is ``\U`` with four digits, which no text can be decoded with.
    r"\\(?:[xX][0-9a-fA-F]{2}|[uU][0-9a-fA-F]{4}|[0-7]{1,3}|[nNrRtTfFvV])"
    r"|&#(?:\d+|[xX][0-9a-fA-F]+);?"
    # A percent sign ends many lines. The byte after it has to be a character, open
    # one that goes on, or continue one: ``100%`` before ``backend/`` is neither.
    r"|%[0-7][0-9a-fA-F]|%(?:[cC][2-9a-fA-F]|[dDeE][0-9a-fA-F]|[fF][0-4])(?=[%&\\\x1b\s]|$)"
    r"|(?<=%[0-9a-fA-F]{2})%[89abAB][0-9a-fA-F]"
)
# As much of the next line as shows whether an encoded character goes on there.
_MAX_ENCODING_CHARS = 40
# Replaces a break that a reading keeps, so that it is not offered again.
_KEPT_BREAK = "\ue008"
# Each cut has several readings of its own. Output is withheld beyond this many
# combinations, or this many characters in all of them.
_MAX_CUT_READINGS = 64
_MAX_CUT_READING_CHARS = 2_000_000
# What quoting puts a backslash before, in either letter case.
_QUOTED_CHARS = {char: char for char in "\\\"'/"} | {
    letter: char
    for letters, char in (("nN", "\n"), ("rR", "\r"), ("tT", "\t"), ("fF", "\f"), ("vV", "\v"))
    for letter in letters
}
_QUOTED_CHAR_RE = re.compile(r"\\([\\\"'/nNrRtTfFvV])")
_MAX_QUOTING_DEPTH = 16
# One character is cut at most between any two of its own, ten in the longest form
# with a fixed length. More rounds than this are no reading of a printed value.
_MAX_SPLIT_ROUNDS = 16
# Private-use stand-ins for characters that open a line and may be a runner's
# prefix or the text itself.
_PREFIX_MARKS = {char: chr(0xE000 + index) for index, char in enumerate("EIWF+>~-")}
# The same for what an encoded character was written with, which can be text that only
# follows a backslash or a percent sign, as in ``C:\\report`` or ``100%20 left``.
_LITERAL_MARKS = {
    char: chr(0xE010 + index) for index, char in enumerate(string.digits + string.ascii_lowercase)
}
_MARK_LITERALS = str.maketrans(
    _LITERAL_MARKS | {char.upper(): mark for char, mark in _LITERAL_MARKS.items()}
)
_DROP_LITERAL_MARKS = dict.fromkeys(map(ord, _LITERAL_MARKS.values()))
# Private-use characters of a text itself, one for one: invisible, so never compared.
_HIDE_LITERAL_MARKS = str.maketrans(dict.fromkeys(_LITERAL_MARKS.values(), "\u200b"))
_MARKED_CHARS = {mark: char.casefold() for char, mark in (_PREFIX_MARKS | _LITERAL_MARKS).items()}
_MARK_PREFIXES = str.maketrans(
    _PREFIX_MARKS | {char.lower(): mark for char, mark in _PREFIX_MARKS.items()}
)
_DROP_MARKS = dict.fromkeys(map(ord, (*_PREFIX_MARKS.values(), _KEPT_BREAK)))
_ENCODED_BREAK_RE = re.compile(
    rf"(?i:{_ESCAPED_WHITESPACE_RE.pattern.removeprefix('(?ix)')}|{_ESCAPED_ESCAPE_RE.pattern.removeprefix('(?i)')})"
)
# One encoded character, however many bytes it takes.
_ENCODED_CHAR_RE = re.compile(
    r"%[c-fC-F][0-9a-fA-F](?:%[89abAB][0-9a-fA-F])+|%[0-9a-fA-F]{2}"
    r"|\\[xX][c-fC-F][0-9a-fA-F](?:\\[xX][89abAB][0-9a-fA-F])+|\\[xX][0-9a-fA-F]{2}"
    r"|\\3[0-7]{2}(?:\\2[0-7]{2})+|\\[0-7]{1,3}"
    r"|\\u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}"
    r"|\\u[0-9a-fA-F]{4}|\\U[0-9a-fA-F]{8}|\\[nNrRtTfFvV]"
    r"|&#(?:\d+|[xX][0-9a-fA-F]+);?|&[a-zA-Z][a-zA-Z0-9]{1,31};?"
)
_MALFORMED_ENCODING_RE = re.compile(
    r"(?ix)(?:"
    r"\\x(?![0-9a-f]{2})"
    r"|\\u(?![0-9a-f]{4})"
    r"|\\U(?![0-9a-f]{8})"
    r"|%(?=[0-9a-z]{2})(?=[0-9a-z]?\d)(?![0-9a-f]{2})"
    r"|&\#x(?![0-9a-f]+;?)"
    r"|&\#(?!x?[0-9a-f]+;?)"
    # A letter or, in another letter case, a mark: it cannot be told which.
    r"|&edot;"
    r")"
)
_UNSUPPORTED_TERMINAL_CONTROL_RE = re.compile(
    r"(?:\x1b(?:P|_|\^|X)|[\x90\x98\x9e\x9f]).*?(?:\x1b\\|\x9c)",
    re.DOTALL,
)


_MAX_HTML_ENTITY_DECODE_PASSES = 64


@functools.cache
def _entities_in_any_case() -> dict[str, str]:
    """HTML's named characters by case-folded name, such as ``colon;`` for ``&COLON;``.

    Names that differ in case only stand for one letter in either case or for marks,
    except ``edot;``, which ``_MALFORMED_ENCODING_RE`` rejects.
    """
    entities: dict[str, str] = {}
    for name, char in html5.items():
        entities.setdefault(name.casefold(), char)
    return entities


def _decode_named_entity(match: re.Match[str]) -> str:
    """Decode the longest name, as ``html.unescape`` does, whatever its letter case."""
    if (exact := html5.get(match.group(1))) is not None:
        return exact
    entities, name = _entities_in_any_case(), match.group(1).casefold()
    for end in range(len(name), 1, -1):
        if name[:end] in entities:
            return entities[name[:end]] + match.group(1)[end:]
    return match.group(0)


def _decode_html_entities(text: str) -> str | None:
    invalid = False

    def decode_numeric(match: re.Match[str]) -> str:
        nonlocal invalid
        encoded = match.group("decimal") or match.group("hex")
        assert encoded is not None
        base = 10 if match.group("decimal") is not None else 16
        try:
            codepoint = int(encoded, base)
            if codepoint > 0x10FFFF or 0xD800 <= codepoint <= 0xDFFF:
                invalid = True
                return ""
            return chr(codepoint)
        except (ValueError, OverflowError):
            invalid = True
            return ""

    decoded_text = text
    for _ in range(_MAX_HTML_ENTITY_DECODE_PASSES):
        numeric_decoded = _NUMERIC_ENTITY_RE.sub(decode_numeric, decoded_text)
        if invalid:
            return None
        decoded = html.unescape(_NAMED_ENTITY_RE.sub(_decode_named_entity, numeric_decoded))
        if decoded == decoded_text:
            return decoded_text
        decoded_text = decoded
    return None


def _decode_escaped_unicode(text: str) -> str | None:
    invalid = False

    def replace_pair(match: re.Match[str]) -> str:
        high = int(match.group("high"), 16)
        low = int(match.group("low"), 16)
        return chr(0x10000 + ((high - 0xD800) << 10) + (low - 0xDC00))

    def replace(match: re.Match[str]) -> str:
        nonlocal invalid
        encoded = match.group("byte") or match.group("short") or match.group("long")
        assert encoded is not None
        try:
            codepoint = int(encoded, 16)
            if 0xD800 <= codepoint <= 0xDFFF:
                invalid = True
                return ""
            return chr(codepoint)
        except (ValueError, OverflowError):
            invalid = True
            return ""

    decoded = _ESCAPED_SURROGATE_PAIR_RE.sub(replace_pair, text)
    decoded = _ESCAPED_UNICODE_RE.sub(replace, decoded)
    return None if invalid else decoded


def _decode_escaped_byte_runs(text: str) -> str | None:
    invalid = False

    def decode_bytes(raw: bytes) -> str:
        nonlocal invalid
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            invalid = True
            return ""

    def replace_hex(match: re.Match[str]) -> str:
        return decode_bytes(bytes.fromhex(match.group(0).lower().replace("\\x", "")))

    def replace_octal(match: re.Match[str]) -> str:
        nonlocal invalid
        values = [int(value, 8) for value in re.findall(r"\\([0-7]{1,3})", match.group(0))]
        if any(value > 0xFF for value in values):
            invalid = True
            return ""
        return decode_bytes(bytes(values))

    decoded = _ESCAPED_BYTE_RUN_RE.sub(replace_hex, text)
    decoded = _ESCAPED_OCTAL_RUN_RE.sub(replace_octal, decoded)
    return None if invalid else decoded


def _decode_escaped_whitespace(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        token = match.group(0).lower()
        # A form feed and a vertical tab end a line too.
        if token in {r"\n", r"\f", r"\v", r"\x0a", r"\u000a", r"\u0000000a", r"\012"}:
            return "\n"
        if token in {r"\r", r"\x0d", r"\u000d", r"\u0000000d", r"\015"}:
            return "\r"
        return "\t"

    return _ESCAPED_WHITESPACE_RE.sub(replace, text)


def _decode_percent_runs(text: str) -> str | None:
    invalid = False

    def replace(match: re.Match[str]) -> str:
        nonlocal invalid
        raw = bytes.fromhex(match.group(0).lower().replace("%", ""))
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            invalid = True
            return ""

    decoded = _PERCENT_BYTE_RUN_RE.sub(replace, text)
    return None if invalid else decoded


def _decode_contract_encodings(text: str) -> str | None:
    if _MALFORMED_ENCODING_RE.search(text):
        return None
    decoded_text = text
    for _ in range(_MAX_HTML_ENTITY_DECODE_PASSES):
        normalized_text = unicodedata.normalize("NFKC", decoded_text)
        html_decoded = _decode_html_entities(normalized_text)
        if html_decoded is None:
            return None
        byte_decoded = _decode_escaped_byte_runs(html_decoded)
        if byte_decoded is None:
            return None
        unicode_decoded = _decode_escaped_unicode(byte_decoded)
        if unicode_decoded is None:
            return None
        percent_decoded = _decode_percent_runs(unicode_decoded)
        if percent_decoded is None:
            return None
        decoded = _decode_escaped_whitespace(percent_decoded)
        if decoded == decoded_text:
            return decoded
        if _MALFORMED_ENCODING_RE.search(decoded):
            return None
        decoded_text = decoded
    return None


def _decode_keeping_literals(text: str, pattern: re.Pattern[str]) -> str | None:
    """Decode what ``pattern`` finds, keeping the written form as ``_LITERAL_MARKS``.

    Marks of an earlier turn can stand inside an encoded character. They are skipped
    to find it and kept with it.
    """
    for _ in range(_MAX_HTML_ENTITY_DECODE_PASSES):
        plain = text.translate(_DROP_LITERAL_MARKS)
        places: Sequence[int] = range(len(text))
        if len(plain) < len(text):
            places = [
                index for index, char in enumerate(text) if ord(char) not in _DROP_LITERAL_MARKS
            ]
        parts: list[str] = []
        position = 0
        for match in pattern.finditer(plain):
            decoded = _decode_contract_encodings(match[0])
            if decoded is None:
                return None
            if decoded == match[0]:
                continue
            start, end = places[match.start()], places[match.end() - 1] + 1
            written = text[start:end].translate(_MARK_LITERALS)
            literal = "".join(char for char in written if ord(char) in _DROP_LITERAL_MARKS)
            # A copy that begins in the written form goes on after a letter or digit.
            # Anything else can begin another encoded character, so it comes last.
            form = decoded + literal if decoded.isalnum() else literal + decoded
            parts += (text[position:start], form)
            position = end
        if not parts:
            return text
        text = "".join((*parts, text[position:]))
    return None


def _fold_case(text: str) -> str:
    """Fold case so that a text and any change of its letter case agree.

    Case folding alone keeps letters apart that share a capital, such as the
    dotless ``ı`` and ``i``. Accents go: some letters gain or lose one with their
    case, such as ``İ``.
    """
    forms = {}
    for char in set(text):
        bare = unicodedata.normalize("NFKD", char.upper().lower().upper().casefold())
        forms[char] = "".join(part for part in bare if unicodedata.category(part) != "Mn")
    return "".join([forms[char] for char in text])


def _normalized_contract_text(
    text: str,
    *,
    preserve_punctuation: bool,
    strip_line_prefixes: bool = True,
    mark_line_prefixes: bool = False,
) -> str | None:
    """Normalize routine verifier-output transformations for leak detection.

    With ``mark_line_prefixes`` the characters that may be a line's prefix stay,
    as ``_PREFIX_MARKS``. The length is then the one without stripping.
    """
    unescaped = _decode_contract_encodings(text)
    if unescaped is None:
        return None
    # The iota below a Greek vowel is a mark that becomes a letter in capitals.
    unescaped = unicodedata.normalize("NFKC", unescaped).replace("\u0345", "ι")
    if mark_line_prefixes:
        unescaped = _LINE_BREAK_RE.sub("\n", unescaped)
    without_ansi = _ANSI_ESCAPE_RE.sub("", unescaped)
    without_ansi = _OSC_ESCAPE_RE.sub("", without_ansi)
    without_ansi = "".join(
        char
        for char in without_ansi
        if char in "\n\r\t" or unicodedata.category(char) not in {"Cc", "Cf", "Mn", "Me"}
    )
    if mark_line_prefixes:
        without_prefixes = _LINE_PREFIX_RUN_RE.sub(
            lambda run: run[0].translate(_MARK_PREFIXES), without_ansi.translate(_DROP_MARKS)
        )
    elif strip_line_prefixes:
        without_prefixes = _LINE_PREFIX_RE.sub("", without_ansi.translate(_DROP_MARKS))
    else:
        without_prefixes = without_ansi.translate(_DROP_MARKS)
    folded = _fold_case(without_prefixes)
    if preserve_punctuation:
        return "".join(
            char
            for char in folded
            if not char.isspace() and unicodedata.category(char) not in {"Cf", "Mn", "Me"}
        )
    return "".join(
        char for char in folded if char.isalnum() or _MARKED_CHARS.get(char, "").isalnum()
    )


def contains_unsupported_terminal_control(text: str) -> bool:
    """Return whether output carries controls outside normalized CSI/OSC."""
    decoded = _decode_contract_encodings(text)
    if decoded is None:
        return True
    if _ESCAPED_TERMINAL_CONTROL_RE.search(decoded):
        return True
    if _OSC_ESCAPE_RE.search(decoded):
        return True
    without_known = _ANSI_ESCAPE_RE.sub("", decoded)
    if _UNSUPPORTED_TERMINAL_CONTROL_RE.search(without_known):
        return True
    return any(
        (unicodedata.category(char) in {"Cc", "Cf", "Cs"} and char not in "\n\r\t")
        or 0x80 <= ord(char) <= 0x9F
        for char in without_known
    )


def contains_transformed_hidden_contract_value(
    text: str,
    values: Iterable[str | None],
) -> bool:
    """Return whether a non-exact normalized copy carries a hidden value."""
    for hidden in values:
        if not hidden:
            continue
        remaining = text.translate(_HIDE_LITERAL_MARKS)
        for variant in hidden_contract_variants((hidden,)):
            remaining = remaining.replace(variant, "")
        normalized_hidden = _normalized_contract_text(hidden, preserve_punctuation=False)
        if normalized_hidden is None:
            return True
        for strip_prefixes in (True, False):
            normalized_remaining = _normalized_contract_text(
                remaining,
                preserve_punctuation=False,
                strip_line_prefixes=strip_prefixes,
            )
            if normalized_remaining is None:
                return True
            if normalized_hidden and normalized_hidden in normalized_remaining:
                return True
        if normalized_hidden:
            continue
        compact_hidden = _normalized_contract_text(hidden, preserve_punctuation=True)
        if compact_hidden is None:
            return True
        for strip_prefixes in (True, False):
            compact_remaining = _normalized_contract_text(
                remaining,
                preserve_punctuation=True,
                strip_line_prefixes=strip_prefixes,
            )
            if compact_remaining is None:
                return True
            if compact_hidden and compact_hidden in compact_remaining:
                return True
    return False


class HiddenValueReach(Enum):
    """Where the last non-exact copy of a hidden value lies in a cut text."""

    CLEAR = "clear"
    IN_TAIL = "in_tail"
    MAY_START_EARLIER = "may_start_earlier"
    """Too little precedes the tail to rule out a copy the text's own start cut."""


def transformed_value_reach(text: str, hidden: str, tail_chars: int) -> HiddenValueReach:
    """Locate a non-exact copy of ``hidden`` relative to the last ``tail_chars``.

    The text is searched as it is: a normalized copy with any character outside
    the exact ones, which are redacted, was altered. Removing the exact copies
    first would break up an altered copy that shares characters with one of them.
    Lengths are compared after normalization, where padding inside a copy is gone,
    so no amount of whitespace moves a copy out of sight.
    """
    text, hidden = (part.translate(_HIDE_LITERAL_MARKS) for part in (text, hidden))
    tail_start = max(0, len(text) - tail_chars)
    targets: set[str] = set()
    for keep in (False, True):
        # The value itself can be shown without the prefixes of its own lines.
        for strip in (True, False):
            target = _normalized_contract_text(
                hidden, preserve_punctuation=keep, strip_line_prefixes=strip
            )
            if target is None:
                return HiddenValueReach.IN_TAIL
            targets.add(target)
        targets.discard("")
        if targets:
            break
        if any(char.isalnum() for char in hidden):
            # Such as ``\42``, a quotation mark: what is compared is not what is read.
            return HiddenValueReach.IN_TAIL
    else:
        return HiddenValueReach.CLEAR
    # Whether the last character is one that is compared: a sign, for one, is not.
    compared, shorter = (
        _normalized_contract_text(part, preserve_punctuation=keep) or ""
        for part in (hidden, hidden.rstrip()[:-1])
    )
    end_is_compared = len(compared) > len(shorter) and compared.startswith(shorter)
    # A copy inside a styling sequence is not visible and marks no visible place.
    styling = [
        match.span()
        for pattern in (_ANSI_ESCAPE_RE, _OSC_ESCAPE_RE)
        for match in pattern.finditer(text)
    ]
    exact = _merged(
        (start, end)
        for start, end in _exact_copies(text, (hidden,))
        if end > tail_start and not any(a < end and start < b for a, b in styling)
    )
    readings = [(text, tail_start, exact)]
    # A copy may be quoted any number of times, so each depth is a text of its own.
    for _ in range(_MAX_QUOTING_DEPTH):
        for keep_literals in (False, True):
            rejoined = _rejoined(text, tail_start, exact, keep_literals=keep_literals)
            if rejoined is None:
                return HiddenValueReach.IN_TAIL
            readings += rejoined
        if not (quoted := [match.span() for match in _QUOTED_CHAR_RE.finditer(text)]):
            break
        unquoted = _QUOTED_CHAR_RE.sub(lambda match: _QUOTED_CHARS[match.group(1)], text)
        _, tail_start, exact = _without(
            [(start, start + 1) for start, _ in quoted], text, tail_start, exact
        )
        text = unquoted
        readings.append((text, tail_start, exact))
    else:
        return HiddenValueReach.IN_TAIL
    found = {
        _reach_in_reading(
            *reading, targets, preserve_punctuation=keep, end_is_compared=end_is_compared
        )
        for reading in readings
    }
    for reach in (HiddenValueReach.IN_TAIL, HiddenValueReach.MAY_START_EARLIER):
        if reach in found:
            return reach
    return HiddenValueReach.CLEAR


_Reading = tuple[str, int, list[tuple[int, int]]]


def _rejoined(
    text: str, tail_start: int, exact: list[tuple[int, int]], *, keep_literals: bool
) -> list[_Reading] | None:
    """Return every reading of ``text`` that joins some of its cut encoded characters.

    With ``keep_literals`` a reading also has the written form of what was decoded.

    Joining and decoding take turns until neither changes the reading: what cuts a
    character can be encoded itself, and joining one can reveal the next. ``None``
    when there are too many readings or one has no end.
    """
    limit = min(_MAX_CUT_READINGS, max(1, _MAX_CUT_READING_CHARS // max(1, len(text))))
    decoders: tuple[Callable[[str], str | None], ...] = (
        _decode_escaped_breaks,
        _decode_contract_encodings,
    )
    if keep_literals:
        decoders = (
            functools.partial(_decode_keeping_literals, pattern=_ENCODED_BREAK_RE),
            functools.partial(_decode_keeping_literals, pattern=_ENCODED_CHAR_RE),
        )
    done: list[_Reading] = []
    pending = [(_single_forms(text), tail_start, exact, False, 0)]
    while pending:
        current, tail_start, exact, cut, rounds = pending.pop()
        if rounds >= _MAX_SPLIT_ROUNDS:
            return None
        if cuts := _cuts(current):
            combinations = 1
            for gaps in cuts:
                combinations *= len(gaps)
                if len(done) + len(pending) + combinations > limit:
                    return None
            for chosen in itertools.product(*cuts):
                # Keeping a break replaces it one for one, so no position moves.
                kept = [(at, at + 1) for at in chosen if isinstance(at, int)]
                gaps = [gap for gap in chosen if not isinstance(gap, int)]
                marked = replace_spans(current, kept, _KEPT_BREAK)
                pending.append((*_without(gaps, marked, tail_start, exact), True, rounds + 1))
            continue
        # Breaks and styling first: a character without a closing mark, such as
        # ``&#10``, would otherwise be decoded before the rest of it is joined.
        for decode in decoders:
            decoded = decode(current)
            if decoded is None:
                return None
            if decoded == current:
                continue
            head, tail = decode(current[:tail_start]), decode(current[tail_start:])
            if head is None or tail is None:
                return None
            tail_start = max(0, min(len(head), len(decoded) - len(tail)))
            exact = _spans_after_decoding(current, exact, len(decoded), decode)
            pending.append((decoded, tail_start, exact, cut or keep_literals, rounds + 1))
            break
        else:
            if cut:
                done.append((current.replace(_KEPT_BREAK, "\n"), tail_start, exact))
    return done


def _cuts(text: str) -> list[list[tuple[int, int] | int]]:
    """Return, for each cut encoded character, what may be done there.

    A wrapped line opens with prefixes or with text that looks like them, so there
    can be several gaps to delete. It may also not be wrapped at all: the last choice
    is the place of a break to keep.
    """
    cuts: list[list[tuple[int, int] | int]] = []
    for match in _CUT_RE.finditer(text):
        start, end = match.end(1), match.end()
        if match.group("break") is None:
            cuts.append([(start, end)])
            continue
        before = text[max(0, match.start() - 3) : match.start()]
        choices: list[tuple[int, int] | int] = []
        while True:
            if _goes_on(before, match.group(1), text[end : end + _MAX_ENCODING_CHARS]):
                choices.append((start, end))
            if (after := _past_prefix(text, end)) is None:
                break
            end = after
        if choices:
            cuts.append([*choices, match.start("break")])
    return cuts


def _past_prefix(text: str, start: int) -> int | None:
    """Return the end of the line prefix at ``start``, whose characters may be encoded.

    Encoded indentation counts as a prefix: it is also the start of the text.
    """
    if prefix := _CUT_PREFIX_RE.match(text, start):
        return prefix.end()
    char, end = _decoded_char(text, start)
    if char in _LETTER_PREFIXES:
        char, end = _decoded_char(text, end)
        if not char.isspace():
            return None
    elif not char.isspace() and char not in _SIGN_PREFIXES:
        return None
    space = _CUT_SPACE_RE.match(text, end)
    return space.end() if space else end


def _decoded_char(text: str, start: int) -> tuple[str, int]:
    """Read one character after any styling, encoded or not, and return its end."""
    if style := _CUT_STYLE_RE.match(text, start):
        start = style.end()
    if encoded := _ENCODED_CHAR_RE.match(text, start):
        decoded = _decode_contract_encodings(encoded[0])
        if decoded is not None and len(decoded) == 1:
            return decoded, encoded.end()
    return text[start : start + 1] or "\0", start + 1


def _goes_on(before: str, begun: str, rest: str) -> bool:
    """Return whether ``rest`` can continue the encoded character ``begun``.

    ``before`` is what precedes it, as long as one encoded byte.
    """
    if rest.startswith(("%", "&", "\\")):
        # Another byte of the same character, or an encoded part of it.
        return True
    joined = begun + rest
    again = _CUT_AGAIN_RE.match(joined)
    cut_again = again is not None and again.end(1) > len(begun)
    if not begun.startswith("&") or joined.startswith("&#"):
        whole = _WHOLE_ENCODING_RE.match(before + joined, len(before))
        return cut_again or (whole is not None and whole.end() > len(before) + len(begun))
    if again is not None and cut_again:
        name = again.group(1)[1:].casefold()
        return any(known.startswith(name) for known in _entities_in_any_case())
    named = _NAMED_ENTITY_RE.match(joined)
    return (
        named is not None and named.end() > len(begun) and _decode_named_entity(named) != named[0]
    )


def _decode_escaped_breaks(text: str) -> str:
    """Decode line breaks and the start of styling, and nothing that is part of a letter."""
    return _decode_escaped_whitespace(_ESCAPED_ESCAPE_RE.sub("\x1b", text))


def _spans_after_decoding(
    text: str,
    spans: list[tuple[int, int]],
    decoded_length: int,
    decode: Callable[[str], str | None],
) -> list[tuple[int, int]]:
    """Map ordered spans; none when an encoded character crosses one of their ends."""
    bounds = [0, *(at for span in spans for at in span), len(text)]
    lengths = []
    for start, end in itertools.pairwise(bounds):
        piece = decode(text[start:end])
        if piece is None:
            return []
        lengths.append(len(piece))
    *places, total = itertools.accumulate(lengths)
    return list(zip(places[::2], places[1::2], strict=True)) if total == decoded_length else []


def _single_forms(text: str) -> str:
    """Replace full-width and similar characters one for one, so positions stay."""
    forms = {
        ord(char): form
        for char in set(text)
        if not char.isascii() and len(form := unicodedata.normalize("NFKC", char)) == 1
    }
    return text.translate(forms)


def _without(
    gaps: list[tuple[int, int]], text: str, tail_start: int, exact: list[tuple[int, int]]
) -> tuple[str, int, list[tuple[int, int]]]:
    """Delete the ordered ``gaps`` and move the cut and the exact copies along."""
    tail_start, *places = _positions_without(
        gaps, [tail_start, *(at for span in exact for at in span)]
    )
    spans = list(zip(places[::2], places[1::2], strict=True))
    return replace_spans(text, gaps, ""), tail_start, spans


def _positions_without(gaps: list[tuple[int, int]], positions: list[int]) -> list[int]:
    """Return where each position lies once the ordered ``gaps`` are deleted."""
    ends = [end for _, end in gaps]
    deleted = [0, *itertools.accumulate(end - start for start, end in gaps)]
    moved = []
    for position in positions:
        index = bisect.bisect_right(ends, position)
        # A position inside a gap moves to its start.
        inside = position - gaps[index][0] if index < len(gaps) else 0
        moved.append(position - deleted[index] - max(0, inside))
    return moved


def _reach_in_reading(
    text: str,
    tail_start: int,
    exact: list[tuple[int, int]],
    targets: set[str],
    *,
    preserve_punctuation: bool,
    end_is_compared: bool,
) -> HiddenValueReach:
    keep = preserve_punctuation
    whole = _normalized_contract_text(text, preserve_punctuation=keep, mark_line_prefixes=True)
    head = _normalized_length(text[:tail_start], preserve_punctuation=keep)
    tail = _normalized_length(text[tail_start:], preserve_punctuation=keep)
    redacted = _normalized_spans(text, exact, preserve_punctuation=keep)
    if whole is None or head is None or tail is None or redacted is None:
        return HiddenValueReach.IN_TAIL
    # A cut inside an escape sequence leaves both sides with characters that
    # the whole does not have, so the earlier of the two estimates counts.
    before = max(0, min(head, len(whole) - tail))
    first = before
    if not end_is_compared:
        # The end of a copy is not compared, so it can lie behind the cut although
        # the last compared character does not.
        while first > 0 and whole[first - 1] in _MARKED_CHARS:
            first -= 1
        first = max(0, first - 1)
    if any(_altered_copy_ends_in(whole, target, redacted, first) for target in targets):
        return HiddenValueReach.IN_TAIL
    certain = sum(char not in _MARKED_CHARS for char in whole[:before])
    if certain < max(map(len, targets)):
        return HiddenValueReach.MAY_START_EARLIER
    return HiddenValueReach.CLEAR


def _altered_copy_ends_in(
    marked: str, target: str, redacted: Iterable[tuple[int, int]], first: int
) -> bool:
    """Return whether a copy of ``target`` that is not all redacted ends at ``first`` or later.

    A marked character can be part of the copy or be left out, separately for each
    one. Every reading is followed at once: bit ``i`` of ``visible`` and ``any_copy``
    says that some reading has matched ``target`` up to its character ``i``.
    """
    places: dict[str, int] = {}
    for index, char in enumerate(target):
        places[char] = places.get(char, 0) | 1 << index
    complete = 1 << (len(target) - 1)
    spans = iter(redacted)
    start, end = next(spans, (len(marked), len(marked)))
    any_copy = visible = 0
    for index, char in enumerate(marked):
        while index >= end and start < len(marked):
            start, end = next(spans, (len(marked), len(marked)))
        plain = _MARKED_CHARS.get(char)
        here = places.get(char if plain is None else plain, 0)
        extended = (any_copy << 1 | 1) & here
        shown = (visible << 1) & here if start <= index < end else extended
        if shown & complete and index >= first:
            return True
        if plain is not None:
            extended |= any_copy & ~complete
            shown |= visible & ~complete
        any_copy, visible = extended, shown
    return False


def _normalized_length(text: str, *, preserve_punctuation: bool) -> int | None:
    normalized = _normalized_contract_text(
        text, preserve_punctuation=preserve_punctuation, strip_line_prefixes=False
    )
    return None if normalized is None else len(normalized)


def _normalized_spans(
    text: str, spans: Iterable[tuple[int, int]], *, preserve_punctuation: bool
) -> list[tuple[int, int]] | None:
    """Map ordered, separate spans of ``text`` to its normalized form, reading it once.

    ``None`` when a part cannot be decoded.
    """
    mapped: list[tuple[int, int]] = []
    cursor = done = 0
    for span in spans:
        bounds = []
        for position in span:
            length = _normalized_length(
                text[cursor:position], preserve_punctuation=preserve_punctuation
            )
            if length is None:
                return None
            done += length
            cursor = position
            bounds.append(done)
        mapped.append((bounds[0], bounds[1]))
    return mapped


def _exact_copies(text: str, values: Iterable[str | None]) -> list[tuple[int, int]]:
    """Every occurrence of every supported form, overlapping ones included, in order."""
    found: set[tuple[int, int]] = set()
    for hidden in hidden_contract_variants(values):
        start = text.find(hidden)
        while start >= 0:
            found.add((start, start + len(hidden)))
            start = text.find(hidden, start + 1)
    return sorted(found)


def redact_hidden_contract_values(
    text: str,
    values: Iterable[str | None],
    *,
    replacement: str = "[REDACTED CONTRACT VALUE]",
) -> str:
    """Remove every supported encoding of harness-owned values from text."""

    return replace_spans(text, hidden_value_spans(text, values), replacement)


def hidden_value_spans(text: str, values: Iterable[str | None]) -> list[tuple[int, int]]:
    """Locate every exact copy, merging copies that share characters.

    All of them are found in the text as it is: removing one copy first would
    leave the rest of another that overlaps it, with nothing left to recognize.
    """
    return _merged(_exact_copies(text, values))


def _merged(copies: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for start, end in copies:
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def replace_spans(text: str, spans: Iterable[tuple[int, int]], replacement: str) -> str:
    """Replace each of the ordered, separate spans."""
    parts: list[str] = []
    position = 0
    for start, end in spans:
        parts += (text[position:start], replacement)
        position = end
    return "".join((*parts, text[position:]))
