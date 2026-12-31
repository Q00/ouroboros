"""Shared redaction for harness-owned verifier values."""

from __future__ import annotations

from collections.abc import Iterable
from enum import Enum
import html
import json
import re
import shlex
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
    r"(?ix)\\(?:n|r|t|x0[9ad]|u000[9ad]|U0000000[9ad]|0(?:11|12|15))"
)
_ESCAPED_UNICODE_RE = re.compile(
    r"\\(?:x(?P<byte>[0-9a-fA-F]{2})|u(?P<short>[0-9a-fA-F]{4})|U(?P<long>[0-9a-fA-F]{8}))"
)
_ESCAPED_SURROGATE_PAIR_RE = re.compile(
    r"\\u(?P<high>[dD][89aAbB][0-9a-fA-F]{2})\\u(?P<low>[dD][c-fC-F][0-9a-fA-F]{2})"
)
_NUMERIC_ENTITY_RE = re.compile(r"&#(?:(?P<decimal>\d+)|[xX](?P<hex>[0-9a-fA-F]+));?")
_ESCAPED_BYTE_RUN_RE = re.compile(r"(?:\\x[0-9a-fA-F]{2})+")
_ESCAPED_OCTAL_RUN_RE = re.compile(r"(?:\\[0-7]{1,3})+")
_PERCENT_BYTE_RUN_RE = re.compile(r"(?:%[0-9a-fA-F]{2})+")
# Repeated, so that a runner's prefix before a value's own leading letter and the
# value alone reduce to the same text.
_LINE_PREFIX_RE = re.compile(r"(?m)^(?:[ \t]*(?:[EIWF][ \t]+|[+>~-][ \t]?))+")
_MALFORMED_ENCODING_RE = re.compile(
    r"(?ix)(?:"
    r"\\x(?![0-9a-f]{2})"
    r"|\\u(?![0-9a-f]{4})"
    r"|\\U(?![0-9a-f]{8})"
    r"|%(?=[0-9a-z]{2})(?=[0-9a-z]?\d)(?![0-9a-f]{2})"
    r"|&\#x(?![0-9a-f]+;?)"
    r"|&\#(?!x?[0-9a-f]+;?)"
    r")"
)
_UNSUPPORTED_TERMINAL_CONTROL_RE = re.compile(
    r"(?:\x1b(?:P|_|\^|X)|[\x90\x98\x9e\x9f]).*?(?:\x1b\\|\x9c)",
    re.DOTALL,
)


_MAX_HTML_ENTITY_DECODE_PASSES = 64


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
        decoded = html.unescape(numeric_decoded)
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
        return decode_bytes(bytes.fromhex(match.group(0).replace("\\x", "")))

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
        if token in {r"\n", r"\x0a", r"\u000a", r"\u0000000a", r"\012"}:
            return "\n"
        if token in {r"\r", r"\x0d", r"\u000d", r"\u0000000d", r"\015"}:
            return "\r"
        return "\t"

    return _ESCAPED_WHITESPACE_RE.sub(replace, text)


def _decode_percent_runs(text: str) -> str | None:
    invalid = False

    def replace(match: re.Match[str]) -> str:
        nonlocal invalid
        raw = bytes.fromhex(match.group(0).replace("%", ""))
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


def _normalized_contract_text(
    text: str,
    *,
    preserve_punctuation: bool,
    strip_line_prefixes: bool = True,
) -> str | None:
    """Normalize routine verifier-output transformations for leak detection."""
    unescaped = _decode_contract_encodings(text)
    if unescaped is None:
        return None
    unescaped = unicodedata.normalize("NFKC", unescaped)
    without_ansi = _ANSI_ESCAPE_RE.sub("", unescaped)
    without_ansi = _OSC_ESCAPE_RE.sub("", without_ansi)
    without_ansi = "".join(
        char
        for char in without_ansi
        if char in "\n\r\t" or unicodedata.category(char) not in {"Cc", "Cf", "Mn", "Me"}
    )
    without_prefixes = (
        _LINE_PREFIX_RE.sub("", without_ansi) if strip_line_prefixes else without_ansi
    )
    folded = "".join(char.casefold() for char in without_prefixes)
    if preserve_punctuation:
        return "".join(
            char
            for char in folded
            if not char.isspace() and unicodedata.category(char) not in {"Cf", "Mn", "Me"}
        )
    return "".join(char for char in folded if char.isalnum())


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
        remaining = text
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

    The text is searched as it is: every normalized copy that does not begin
    where an exact one does was altered. Removing the exact copies first would
    break up an altered copy that shares characters with one of them. Lengths are
    compared after normalization, where padding inside a copy is gone, so no
    amount of whitespace moves a copy out of sight.
    """
    tail_start = max(0, len(text) - tail_chars)
    targets: set[str] = set()
    for keep in (False, True):
        # Lines of the value can be prefixed, or joined with their own letters kept.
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
    else:
        return HiddenValueReach.CLEAR
    longest = max(map(len, targets))
    # A copy inside a styling sequence is not visible and marks no visible place.
    styling = [
        match.span()
        for pattern in (_ANSI_ESCAPE_RE, _OSC_ESCAPE_RE)
        for match in pattern.finditer(text)
    ]
    exact = sorted(
        {
            start
            for start, end in _exact_copies(text, (hidden,))
            if end > tail_start and not any(a < end and start < b for a, b in styling)
        }
    )
    line_end = text.find("\n", tail_start) + 1 or len(text)
    reach = HiddenValueReach.CLEAR
    for strip in (True, False):
        whole = _normalized_contract_text(
            text, preserve_punctuation=keep, strip_line_prefixes=strip
        )
        head = _normalized_contract_text(
            text[:tail_start], preserve_punctuation=keep, strip_line_prefixes=strip
        )
        offsets = _normalized_offsets(
            text, exact, preserve_punctuation=keep, strip_line_prefixes=strip
        )
        first_line = _normalized_contract_text(
            text[tail_start:line_end], preserve_punctuation=keep, strip_line_prefixes=False
        )
        rest = _normalized_contract_text(
            text[line_end:], preserve_punctuation=keep, strip_line_prefixes=strip
        )
        if whole is None or head is None or first_line is None or rest is None or offsets is None:
            return HiddenValueReach.IN_TAIL
        # A cut inside an escape sequence leaves both sides with characters that
        # the whole does not have, so the earlier of the two estimates counts.
        before = max(0, min(len(head), len(whole) - len(first_line) - len(rest)))
        known = set(offsets.values())
        for target in targets:
            found = whole.find(target, max(0, before - len(target) + 1))
            while found >= 0:
                if found not in known:
                    return HiddenValueReach.IN_TAIL
                found = whole.find(target, found + 1)
        if before < longest:
            reach = HiddenValueReach.MAY_START_EARLIER
    return reach


def _normalized_offsets(
    text: str,
    positions: Iterable[int],
    *,
    preserve_punctuation: bool,
    strip_line_prefixes: bool,
) -> dict[int, int] | None:
    """Map ordered positions in ``text`` to its normalized form, reading it once.

    ``None`` when a part cannot be decoded.
    """
    offsets: dict[int, int] = {}
    cursor = done = 0
    for position in positions:
        # The rest of the current line, whole lines, then the start of a line.
        # Only the last two begin where a line prefix can stand.
        line_end = text.find("\n", cursor, position) + 1 or position
        last_line = max(line_end, text.rfind("\n", cursor, position) + 1)
        mid_line = cursor > 0 and text[cursor - 1] != "\n"
        for start, end, strip in (
            (cursor, line_end, strip_line_prefixes and not mid_line),
            (line_end, last_line, strip_line_prefixes),
            (last_line, position, strip_line_prefixes),
        ):
            piece = _normalized_contract_text(
                text[start:end],
                preserve_punctuation=preserve_punctuation,
                strip_line_prefixes=strip,
            )
            if piece is None:
                return None
            done += len(piece)
        cursor = position
        offsets[position] = done
    return offsets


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
    merged: list[tuple[int, int]] = []
    for start, end in _exact_copies(text, values):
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
