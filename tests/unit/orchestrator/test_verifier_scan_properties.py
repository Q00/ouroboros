"""Property tests for the hidden-value scan and the evidence path lookup.

Each fast implementation is compared with the direct definition it replaced, on
random inputs built from the fragments that take part in the rules.
"""

from __future__ import annotations

from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
import random
import re
import time
import unicodedata

import pytest

from ouroboros.orchestrator import contract_redaction as redaction
from ouroboros.orchestrator.workspace_evidence_paths import (
    is_untracked_evidence_path,
    is_untracked_top_level_evidence_path,
    tracked_evidence_paths,
)

_FRAGMENTS = (
    *("\\x1b", "\\n", "\\u0041", "&amp;", "&#65;", "&#x41", "%41", "%C3%A9", "\\303\\251"),
    *("\x1b[31m", "\x1b]0;t\x07", "\x1bP", "\x1b\\", "\x90", "\x9c", "\u200b", "\u0301", "\u20dd"),
    *("E   ", "> ", "\n", " ", "\t", "a", "B", "ab", "1", "-", "==", "'", '"', "\\", "%", "&"),
    *("é", "ß", "İ", "Ａ", "\ud800", "ς", "Σ", "_", "✓"),
)
_UNSUPPORTED_SEQUENCE_RE = re.compile(
    r"(?:\x1b(?:P|_|\^|X)|[\x90\x98\x9e\x9f]).*?(?:\x1b\\|\x9c)", re.DOTALL
)


def _reference_normalized(
    text: str, *, preserve_punctuation: bool, strip_prefixes: bool
) -> str | None:
    decoded = redaction._decode_contract_encodings(text)
    if decoded is None:
        return None
    decoded = unicodedata.normalize("NFKC", decoded)
    decoded = redaction._OSC_ESCAPE_RE.sub("", redaction._ANSI_ESCAPE_RE.sub("", decoded))
    visible = "".join(
        char
        for char in decoded
        if char in "\n\r\t" or unicodedata.category(char) not in {"Cc", "Cf", "Mn", "Me"}
    )
    if strip_prefixes:
        visible = redaction._LINE_PREFIX_RE.sub("", visible)
    folded = "".join(char.casefold() for char in visible)
    if preserve_punctuation:
        return "".join(
            char
            for char in folded
            if not char.isspace() and unicodedata.category(char) not in {"Cf", "Mn", "Me"}
        )
    return "".join(char for char in folded if char.isalnum())


def _reference_contains_transformed(text: str, values: list[str]) -> bool:
    for hidden in filter(None, values):
        remaining = text
        for variant in redaction.hidden_contract_variants((hidden,)):
            remaining = remaining.replace(variant, "")
        for preserve in (False, True):
            needle = _reference_normalized(
                hidden, preserve_punctuation=preserve, strip_prefixes=True
            )
            if needle is None:
                return True
            for strip in (True, False):
                haystack = _reference_normalized(
                    remaining, preserve_punctuation=preserve, strip_prefixes=strip
                )
                if haystack is None or (needle and needle in haystack):
                    return True
            if needle:
                break
    return False


def _reference_unsupported_control(text: str) -> bool:
    decoded = redaction._decode_contract_encodings(text)
    if decoded is None or redaction._ESCAPED_TERMINAL_CONTROL_RE.search(decoded):
        return True
    if redaction._OSC_ESCAPE_RE.search(decoded):
        return True
    rest = redaction._ANSI_ESCAPE_RE.sub("", decoded)
    return bool(_UNSUPPORTED_SEQUENCE_RE.search(rest)) or any(
        (unicodedata.category(char) in {"Cc", "Cf", "Cs"} and char not in "\n\r\t")
        or 0x80 <= ord(char) <= 0x9F
        for char in rest
    )


@pytest.mark.parametrize("seed", range(8))
def test_hidden_value_scan_equals_its_definition(seed: int) -> None:
    rng = random.Random(seed)
    seen = set()
    for _ in range(1500):
        hidden = ["".join(rng.choices(_FRAGMENTS, k=rng.randint(0, 3))) for _ in range(2)]
        text = "".join(rng.choices((*_FRAGMENTS, *hidden), k=rng.randint(0, 9)))
        transformed = redaction.contains_transformed_hidden_contract_value(text, hidden)
        unsupported = redaction.contains_unsupported_terminal_control(text)
        assert transformed == _reference_contains_transformed(text, hidden), (text, hidden)
        assert unsupported == _reference_unsupported_control(text), text
        seen.add((transformed, unsupported))
    assert len(seen) == 4  # every verdict pair was exercised


@pytest.mark.parametrize(
    ("text", "hidden"),
    [
        # pytest's "E   " prefix lands inside the value: found only without prefixes.
        ("total\nE   42 ok", "total 42 ok"),
        # The value's own "E" starts a line: found only with prefixes kept.
        ("grade\nE total", "grade E total"),
    ],
)
def test_value_is_found_with_and_without_line_prefixes(text: str, hidden: str) -> None:
    assert redaction.contains_transformed_hidden_contract_value(text, [hidden])


def test_unterminated_control_sequences_are_scanned_in_linear_time() -> None:
    # Each opener used to search the whole rest of the text for a terminator:
    # 16,000 characters took 0.66 s, so this input would take over a minute.
    started = time.perf_counter()
    assert redaction.contains_unsupported_terminal_control("\x90" * 200_000)
    assert time.perf_counter() - started < 10


def _related(relative: PurePath, tracked: PurePath) -> bool:
    return relative == tracked or relative in tracked.parents or tracked in relative.parents


@pytest.mark.parametrize("flavour", [PurePosixPath, PureWindowsPath])
@pytest.mark.parametrize("seed", range(4))
def test_evidence_lookup_equals_comparison_with_every_tracked_path(
    seed: int, flavour: type[PurePath]
) -> None:
    rng = random.Random(seed)

    def path() -> PurePath:
        first = rng.choice(("evidence", "evidence", "Evidence", "src", "evidence2", "."))
        return flavour(first, *rng.choices(("a", "A", "b", "evidence"), k=rng.randint(0, 3)))

    seen = set()
    for _ in range(1500):
        tracked = frozenset(path() for _ in range(rng.randint(0, 4)))
        relative, is_directory = rng.choice((path(), flavour())), rng.random() < 0.5
        expected = (
            relative.parts[:1] == ("evidence",)
            and (len(relative.parts) > 1 or is_directory)
            and not any(_related(relative, item) for item in tracked)
        )
        actual = is_untracked_evidence_path(
            relative, tracked_evidence=tracked_evidence_paths(tracked), is_directory=is_directory
        )
        assert actual == expected, (relative, tracked)
        assert actual == is_untracked_top_level_evidence_path(
            relative, tracked_paths=tracked, is_directory=is_directory
        )
        seen.add(actual)
    assert seen == {True, False}


def test_unknown_tracked_set_never_hides_evidence() -> None:
    assert tracked_evidence_paths(None) is None
    assert not is_untracked_top_level_evidence_path(
        Path("evidence/a"), tracked_paths=None, is_directory=False
    )
