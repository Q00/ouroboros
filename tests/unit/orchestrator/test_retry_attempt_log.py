"""The retry loop continues while a failure changes and stops when it repeats."""

from __future__ import annotations

from html.entities import html5
import itertools
import json
import random
import shlex
import sys
import textwrap
from typing import Any
import unicodedata
from unittest.mock import AsyncMock, MagicMock

import pytest

from ouroboros.core.seed import AcceptanceCriterionSpec
from ouroboros.orchestrator import contract_redaction
from ouroboros.orchestrator.parallel_executor import ParallelACExecutor
from ouroboros.orchestrator.parallel_executor_models import ACExecutionOutcome, ACExecutionResult
from ouroboros.orchestrator.retry_hints import (
    AttemptLog,
    build_ac_retry_prompt,
    build_assertion_safe_retry_hint,
    output_fingerprint,
    worker_output_tail,
)
from ouroboros.orchestrator.verifier import VerifierVerdict
from ouroboros.orchestrator.verify_gate_outcome import _VerifyGateOutcome
from tests.unit.orchestrator.test_parallel_executor_verify_by_default import (
    _seed_with_specs,
    _StubAdapter,
)

SPEC = AcceptanceCriterionSpec(description="ac", verify_command="run-hidden-check --strict")


def _rejected(
    output_tail: str,
    reason: str = "verify_command exited 1",
    worker_output_tail: str | None = None,
    output_fingerprint: str | None = None,
) -> ACExecutionResult:
    """A result as the verify gate returns it: one failure class for every rejection."""
    return ACExecutionResult(
        ac_index=0,
        ac_content="ac",
        success=False,
        error=reason,
        outcome=ACExecutionOutcome.FAILED,
        atomic_verifier_verdict=VerifierVerdict(
            passed=False, reasons=(reason,), failure_class="EVIDENCE_MISSING"
        ),
        verify_gate_outcome=_VerifyGateOutcome(
            passed=False,
            reason=reason,
            output_tail=output_tail,
            worker_output_tail=worker_output_tail,
            output_fingerprint=output_fingerprint,
        ),
    )


def _log(*outputs: str) -> AttemptLog:
    log = AttemptLog()
    for output in outputs:
        rejected = _rejected(output[-2000:], output_fingerprint=output_fingerprint(output))
        log.record(0, rejected, SPEC)
    return log


def test_a_changing_failure_is_not_stuck() -> None:
    assert not _log("10 failed, 2 passed", "1 failed, 11 passed").is_stuck(0)


def _pytest_tail(duration: str, name: str = "test_login") -> str:
    """Pytest's last lines: the padding shrinks as the duration grows."""
    failure = f"FAILED tests/test_a.py::{name} - assert 0"
    return f"{' FAILURES ':=^80}\n{failure}\n{f' 1 failed in {duration} ':=^80}\n"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (_pytest_tail("0.31s"), _pytest_tail("12.04s")),
        (_pytest_tail("59.90s"), _pytest_tail("61.20s (0:01:01)")),
        ("x" * 1990 + "\n" + _pytest_tail("9.99s"), "x" * 1990 + "\n" + _pytest_tail("10.01s")),
        (
            "--- FAIL: TestX (0.01s)\nFAIL\nFAIL\texample.com/x\t0.312s\nFAIL",
            "--- FAIL: TestX (0.20s)\nFAIL\nFAIL\texample.com/x\t0.518s\nFAIL",
        ),
        (
            "  ✕ adds\nSnapshots:   0 total\nTime:        1.2 s",
            "  ✕ adds\nSnapshots:   0 total\nTime:        2.4 s",
        ),
        ("# todo 0\n# duration_ms 41.2", "# todo 0\n# duration_ms 39.8"),
        (
            "   × adds\n   Start at  10:00:00\n   Duration  310ms "
            "(transform 20ms, setup 0ms, collect 15ms, tests 3ms, environment 0ms, prepare 50ms)",
            "   × adds\n   Start at  10:00:09\n   Duration  402ms "
            "(transform 31ms, setup 0ms, collect 15ms, tests 4ms, environment 0ms, prepare 50ms)",
        ),
        (
            "not ok 1 - adds\n  ---\n  duration_ms: 1.23\n  type: 'test'",
            "not ok 1 - adds\n  ---\n  duration_ms: 4.5\n  type: 'test'",
        ),
    ],
)
def test_run_noise_does_not_hide_a_repeated_failure(first: str, second: str) -> None:
    assert _log(first, second).is_stuck(0)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("p95 latency 9.2s, limit 1s", "p95 latency 1.3s, limit 1s"),
        ("render finished in 9.2s", "render finished in 1.3s"),
        ("expected 0xff got 0x01", "expected 0xff got 0x02"),
        ("mismatch at 0x10", "mismatch at 0x80"),
        ("FAIL\nLatency 9s", "FAIL\nLatency 2s"),
        ("FAIL Latency 9s", "FAIL Latency 2s"),
        ("--- FAIL: Latency (9s) exceeds limit 1s", "--- FAIL: Latency (2s) exceeds limit 1s"),
        ("--- FAIL: L (9.00s) exceeds limit 1s", "--- FAIL: L (2.00s) exceeds limit 1s"),
        ("expected offset < 16, failed at 0x20", "expected offset < 16, failed at 0x11"),
        (
            "2026-01-01T00:00:00Z != expected 2026-01-03T00:00:00Z",
            "2026-01-02T00:00:00Z != expected 2026-01-03T00:00:00Z",
        ),
        ("Duration 9s exceeds limit 1s", "Duration 2s exceeds limit 1s"),
        ("Duration 9s", "Duration 2s"),
        (
            "1 failed request completed in 9s (limit 1s)",
            "1 failed request completed in 2s (limit 1s)",
        ),
        ("Time: 9 s", "Time: 2 s"),
        ("duration_ms: 900", "duration_ms: 200"),
        ("observed:\n  duration_ms: 900", "observed:\n  duration_ms: 200"),
        ("# duration_ms 900", "# duration_ms 200"),
        ("✖ p95 exceeds 100 ms (900 ms)", "✖ p95 exceeds 100 ms (200 ms)"),
        ("✓ warm-up 900ms\n1 failed", "✓ warm-up 200ms\n1 failed"),
        ("Time:        9 s", "Time:        2 s"),
        ("   Start at  10:00:00", "   Start at  10:00:09"),
        ("✖ p95 900ms", "✖ p95 200ms"),
        ("bar =====", "bar ==="),
        ("no file /tmp_output_a", "no file /tmp_output_b"),
        ("FAILED tests/tmp_reports/test.py", "FAILED tests/tmp_results/test.py"),
        ("FAILED tests/tmp_case1x/test.py", "FAILED tests/tmp_case2x/test.py"),
        ("FAILED /tmp/tmp_reports/test.py", "FAILED /tmp/tmp_results/test.py"),
        ("FAILED suites/pytest-7/test.py", "FAILED suites/pytest-8/test.py"),
        ("diff /project/tmp/tmp.expected", "diff /project/tmp/tmp.received"),
        ("diff /tmp/tmp.expected", "diff /tmp/tmp.received"),
        (
            "   Duration  900ms (login 9ms)",
            "   Duration  200ms (logout 2ms)",
        ),
        (
            "   Start at  10:00:00\n   Duration  900ms (login 9ms)",
            "   Start at  10:00:00\n   Duration  200ms (logout 2ms)",
        ),
        ("got:\n=== login ===", "got:\nlogin"),
        (
            "   Start at  10:00:00\n   Duration  900ms (transform 9ms, setup 2ms)",
            "   Start at  10:00:00\n   Duration  900ms (transform 9ms, tests 2ms)",
        ),
        (
            "[<A object at 0x7f0000000010>, <A object at 0x7f0000000010>]",
            "[<A object at 0x7f0000000010>, <A object at 0x7f0000000020>]",
        ),
        (
            "expected /tmp/pytest-of-user/pytest-3/a0/f\nactual /tmp/pytest-of-user/pytest-3/a0/f",
            "expected /tmp/pytest-of-user/pytest-3/a0/f\nactual /tmp/pytest-of-user/pytest-4/a0/f",
        ),
        # A time that is gone is not one that changed.
        ("1 failed in 0.31s", "1 failed"),
        ("== 1 failed in 0.31s ==", "== 1 failed =="),
        ("FAIL\nFAIL\texample.com/x\t0.312s", "FAIL\nFAIL\texample.com/x"),
        ("--- FAIL: TestX (0.01s)", "--- FAIL: TestX"),
        ("Snapshots:   0 total\nTime:        1.2 s", "Snapshots:   0 total\n"),
        ("not ok 1 - a\n  ---\n  duration_ms: 1.23", "not ok 1 - a\n  ---\n  duration_ms:"),
        # Whole outputs of 2,000 characters: the time grew by one, the count lost one.
        (
            "12 mismatches\n" + "x" * 1965 + "\n1 failed in 9.90s\n\n\n",
            "2 mismatches\n" + "x" * 1965 + "\n1 failed in 10.90s\n\n\n",
        ),
        ("2026-01-01T00:00:00Z,900 ERROR timeout", "2026-01-01T00:00:00Z,200 ERROR timeout"),
        ("2026-01-01T00:00:00Z ERROR-RATE=0.25", "2026-01-02T00:00:00Z ERROR-RATE=0.25"),
        ("2026-01-01 00:00:00-900 ERROR timeout", "2026-01-01 00:00:00-200 ERROR timeout"),
        ("got:\n=== login ===", "got:\n===== login ====="),
        ("FAIL\tlatency\t0.900s", "FAIL\tlatency\t0.200s"),
        ("Snapshots: 9 taken\nTime:  9 s", "Snapshots: 9 taken\nTime:  2 s"),
        (
            "   Duration  900ms (transform 9ms) (FAILED login)",
            "   Duration  900ms (transform 9ms) (FAILED logout)",
        ),
        (
            "FAILED fixtures/pytest-of-user/pytest-1/test.py",
            "FAILED fixtures/pytest-of-user/pytest-2/test.py",
        ),
        ("  ---\n  duration_ms: 900", "  ---\n  duration_ms: 200"),
        ("no /tmp/tmpcase900x/file", "no /tmp/tmpcase200x/file"),
        (
            "✖ p95 exceeds 100 ms (900 ms)\n# todo 0\n# duration_ms 41.2",
            "✖ p95 exceeds 100 ms (200 ms)\n# todo 0\n# duration_ms 41.2",
        ),
        ("diff /project/tmp/tmpab12cd34", "diff /project/tmp/tmpzz98yy76"),
        ("FAILED test_a\n" + "x" * 1986, "FAILED test_b\n" + "x" * 1986),
        ("FAILED test_a\n" + "pad\n" * 600, "FAILED test_b\n" + "pad\n" * 496 + "yy"),
        ("x" * 2100 + " 10 wrong", "x" * 2100 + " 1 wrong"),
        ("x" * 2100 + " 10 wrong\nexit status 1", "x" * 2100 + " 1 wrong\nexit status 1"),
        ("expected 09:00:00 got 10:00:00", "expected 09:00:00 got 09:30:00"),
        ("/private/tmp/ws/tests/test_a.py::test_x", "/private/tmp/ws/tests/test_b.py::test_y"),
        (_pytest_tail("0.31s"), _pytest_tail("0.31s", "test_logout")),
    ],
)
def test_a_value_under_test_is_not_noise(first: str, second: str) -> None:
    assert not _log(first, second).is_stuck(0)


@pytest.mark.parametrize(
    "command",
    [
        "python -m checker --token-order alpha,beta,gamma --expect SECRET_ANSWER_42",
        "python - <<'PY'\n"
        + "\n".join(f"assert run({i}) == SECRET_{i}" for i in range(110))
        + "\nPY",
    ],
)
@pytest.mark.parametrize(
    "shown",
    [str, json.dumps, repr, shlex.quote, lambda text: textwrap.indent(text, "E   ")],
    ids=["raw", "json", "repr", "shell", "prefixed"],
)
@pytest.mark.parametrize("after", [560, 1950, 1990])
def test_a_cut_through_an_echoed_check_leaks_nothing(command: str, after: int, shown: Any) -> None:
    spec = AcceptanceCriterionSpec(description="ac", verify_command=command)
    output = "start\n" * 400 + shown(command) + "\n" + ("detail line\n" * 200)[:after]
    result = _rejected(output[-2000:], worker_output_tail=worker_output_tail(output, spec))
    restored = _rejected(output[-2000:])

    for attempt in (result, restored):
        log = AttemptLog()
        log.record(0, attempt, spec)
        log.record(0, attempt, spec)
        hint = build_assertion_safe_retry_hint(
            outcome=attempt.verify_gate_outcome, result=attempt, manifest=None, spec=spec
        )
        for text in (log.render_earlier(0), hint):
            assert "SECRET" not in text


@pytest.mark.parametrize("size", [50, 98, 308, 2508])
def test_a_check_echoed_many_times_leaks_nothing(size: int) -> None:
    command = f"check {'a b ' * size}"[: size - 25] + " --expect SECRET_ANSWER_42"
    spec = AcceptanceCriterionSpec(description="ac", verify_command=command)

    # The longest command fills the examined window about 18 times over.
    for repeats in range(1, 140 if size < 1_000 else 30):
        assert "SECRET" not in worker_output_tail(f"{command}\n" * repeats + "failed\n", spec)


@pytest.mark.parametrize("gap", [10, 5_000, 200_000, 1_100_000])
def test_padding_inside_an_echo_does_not_carry_its_end_past_redaction(gap: int) -> None:
    spec = AcceptanceCriterionSpec(description="ac", verify_command="check --expect HIDDEN_42")

    assert "HIDDEN" not in worker_output_tail("check --expect" + " " * gap + "HIDDEN_42", spec)


def test_removing_one_hidden_value_does_not_hide_another_that_contains_it() -> None:
    spec = AcceptanceCriterionSpec(
        description="ac",
        verify_command="python check.py  --assert READY --expect SECRET_ANSWER_42",
        output_assertion="READY",
    )
    echo = "python check.py --assert READY --expect SECRET_ANSWER_42\n"

    for padding in range(1_900, 2_100, 5):
        for lead in ("", "READY\n" * 50, "detail\n" * 900):
            assert "SECRET" not in worker_output_tail(lead + echo + "x" * padding, spec)


@pytest.mark.parametrize(
    ("command", "assertion", "printed"),
    [
        (
            "check.py --status READY",
            "READY SECRET_ANSWER_42",
            "check.py --status READY SECRET_ANSWER_42",
        ),
        (
            "READY run.py --strict",
            "SECRET_ANSWER_42 READY",
            "SECRET_ANSWER_42 READY run.py --strict",
        ),
        ("abcab", "zz", "abcabcab"),
    ],
)
def test_overlapping_hidden_values_are_removed_as_one(
    command: str, assertion: str, printed: str
) -> None:
    spec = AcceptanceCriterionSpec(
        description="ac", verify_command=command, output_assertion=assertion
    )

    for padding in (0, 1_900, 1_970, 1_999, 2_100):
        tail = worker_output_tail(f"{printed}\n" + "x" * padding, spec)
        assert not any(part in tail for part in ("SECRET", "ANSWER", "42", "strict", "cab"))


@pytest.mark.parametrize(
    "printed",
    [
        "READY SECRET_ANSWER_42 READY  SECRET_ANSWER_42 READY",
        "READY  SECRET_ANSWER_42 READY SECRET_ANSWER_42 READY",
        "READY SECRET_ANSWER_42 READY SECRET_ANSWER_42 READY  SECRET_ANSWER_42 READY",
    ],
)
def test_an_altered_copy_that_shares_words_with_an_exact_one_is_seen(printed: str) -> None:
    spec = AcceptanceCriterionSpec(
        description="ac", verify_command="check.py", output_assertion="READY SECRET_ANSWER_42 READY"
    )

    for lead in ("", "detail\n" * 900):
        for padding in (0, 1_900, 1_970, 1_985, 2_100):
            output = f"{lead}{printed}\n" + "x" * padding
            assert "SECRET" not in worker_output_tail(output, spec)
            result = _rejected("", reason=output[-1_900:])
            assert "SECRET" not in build_assertion_safe_retry_hint(
                outcome=result.verify_gate_outcome, result=result, manifest=None, spec=spec
            )


def test_a_cut_inside_a_styling_sequence_leaks_nothing() -> None:
    spec = AcceptanceCriterionSpec(
        description="ac", verify_command="check.py", output_assertion="expected SECRET_42"
    )
    styled = "expected \x1b[38;2;255;128;128mSECRET_42\x1b[0m"
    titled = "\x1b]0;expected SECRET_42\x07ＥＸＰＥＣＴＥＤ ＳＥＣＲＥＴ＿４２"

    for padding in range(1_940, 2_005):
        for printed in (styled, titled):
            tail = worker_output_tail(f"{printed}\n" + "x" * padding, spec)
            assert "SECRET" not in tail and "ＳＥＣ" not in tail


@pytest.mark.parametrize("prefix", ["E   ", "> ", "- E "])
def test_a_runner_prefix_does_not_hide_a_line_with_its_own_leading_letter(prefix: str) -> None:
    command = "python - <<'P'\nE = \"SECRET_42\"\nassert E\nP"
    spec = AcceptanceCriterionSpec(description="ac", verify_command=command)
    first, *others = command.split("\n")

    for echo in (
        textwrap.indent(command, prefix),
        "\n".join((first, *(prefix + line for line in others))),
        command.replace("\n", "  "),
    ):
        for padding in range(1_900, 2_000, 10):
            assert "SECRET" not in worker_output_tail(f"{echo}\n" + "x" * padding, spec)


@pytest.mark.parametrize("prefix", ["E   ", "> ", "- E "])
@pytest.mark.parametrize("width", range(10, 40, 3))
def test_a_wrapped_and_prefixed_value_leaks_nothing(prefix: str, width: int) -> None:
    command = """python -c 'E = 0; assert E == 42, "SECRET_42"'"""
    spec = AcceptanceCriterionSpec(description="ac", verify_command=command)
    echo = textwrap.indent(textwrap.fill(command, width=width), prefix)

    for padding in (0, *range(1_900, 2_000, 10)):
        assert "SECRET" not in worker_output_tail(f"{echo}\n" + "x" * padding, spec)


@pytest.mark.parametrize(
    "line_break", ["\r", "\r\n", "\\r", "\\f", "\\v", "\v", "\f", "\x85", "\u2028"]
)
def test_a_prefix_after_any_line_break_leaks_nothing(line_break: str) -> None:
    spec = AcceptanceCriterionSpec(
        description="ac", verify_command="check.py", output_assertion="expected SECRET_42"
    )

    for padding in (0, *range(1_900, 2_000, 5)):
        echo = f"E   expected{line_break}E   SECRET_42\n"
        assert "SECRET" not in worker_output_tail(echo + "x" * padding, spec)


@pytest.mark.parametrize("prefix", ["", "E   ", "\x1b[31mE   "])
@pytest.mark.parametrize(
    "encode",
    [
        json.dumps,
        lambda value: "".join(f"\\x{ord(char):02x}" for char in value),
        lambda value: "".join(f"\\u{ord(char):04x}" for char in value),
        lambda value: "".join(f"%{ord(char):02X}" for char in value),
        lambda value: "".join(f"&#{ord(char)};" for char in value),
    ],
)
def test_a_wrap_inside_an_encoded_character_leaks_nothing(encode: Any, prefix: str) -> None:
    value = "expected_result\nSECRET_42"
    spec = AcceptanceCriterionSpec(
        description="ac", verify_command="check.py", output_assertion=value
    )
    # The end of the value in the form it was printed in.
    ending = encode("SECRET_42").strip('"')[-12:]

    for width in range(12, 30):
        echo = textwrap.indent(textwrap.fill(encode(value), width=width), prefix)
        for padding in (0, *range(1_900, 2_000, 9)):
            shown = worker_output_tail(f"{echo}\n" + "x" * padding, spec)
            assert ending not in "".join(shown.replace(prefix, "").split())


@pytest.mark.parametrize("cut", ["\n", "\nE   ", "\x1b[31m", "\x1b[0m\r\n> "])
@pytest.mark.parametrize("wide", [False, True])
@pytest.mark.parametrize("newline", ["%0A", "\\n", "\\x0a", "\\u000a", "\\U0000000a", "&#10;"])
def test_an_encoded_character_cut_anywhere_leaks_nothing(
    newline: str, wide: bool, cut: str
) -> None:
    spec = AcceptanceCriterionSpec(
        description="ac", verify_command="check.py", output_assertion="expected_result\nSECRET_42"
    )
    printed = "".join(chr(ord(char) + 0xFEE0) for char in newline) if wide else newline
    places = [{at} for at in range(1, len(printed))] + [set(range(1, len(printed)))]

    for at in places:
        broken = "".join((cut if i in at else "") + char for i, char in enumerate(printed))
        for padding in (0, *range(1_975, 1_995, 3)):
            output = f"expected_result{broken}SECRET_42\n" + "x" * padding
            assert "SECRET" not in worker_output_tail(output, spec)


@pytest.mark.parametrize("prefix", ["", "E   ", "- E "])
def test_a_letter_after_a_cut_character_stays_part_of_the_value(prefix: str) -> None:
    spec = AcceptanceCriterionSpec(
        description="ac", verify_command="check.py", output_assertion="SECT E RET_42"
    )
    printed = f"SEC%5\n{prefix}4%20\n{prefix}E \x1b[0m%2\n{prefix}0RET_42\n"

    for padding in (0, *range(1_975, 1_998)):
        assert "RET_42" not in worker_output_tail(printed + "x" * padding, spec)


@pytest.mark.parametrize("cut", ["\nE   ", "\x1b[31m", "\x1b[0m\n- E "])
@pytest.mark.parametrize("layers", [1, 2, 3])
def test_a_cut_that_is_encoded_itself_leaks_nothing(layers: int, cut: str) -> None:
    spec = AcceptanceCriterionSpec(
        description="ac", verify_command="check.py", output_assertion="expected SECRET_42"
    )
    printed = f"expected%2{cut}0SECRET_42"
    for _ in range(layers):
        printed = json.dumps(printed)

    for padding in (0, *range(1_975, 1_995)):
        assert "SECRET" not in worker_output_tail(f"{printed}\n" + "0" * padding, spec)


@pytest.mark.parametrize("change", [str.lower, str.upper, str.swapcase])
@pytest.mark.parametrize("cut", ["\n", " \nE   ", "%2\nE   0", "\\x2\nE   0"])
def test_a_copy_in_another_letter_case_leaks_nothing(cut: str, change: Any) -> None:
    spec = AcceptanceCriterionSpec(
        description="ac", verify_command="check.py", output_assertion="expected SECRET_42"
    )
    printed = change(f"E   expected{cut}SECRET_42")

    for padding in (0, *range(1_975, 1_995)):
        shown = worker_output_tail(f"{printed}\n" + "x" * padding, spec)
        assert "SECRET" not in shown.upper()


@pytest.mark.parametrize(
    "printed",
    [
        "expected%2\nE   0SECRET&#9\nE   5;42",
        "expected%2\n0SECRET_\n42",
        "expected %5\n3ECRET_\\\n42",
    ],
)
@pytest.mark.parametrize("layers", [0, 1, 2])
def test_two_ways_to_read_a_cut_are_both_searched(printed: str, layers: int) -> None:
    spec = AcceptanceCriterionSpec(
        description="ac", verify_command="check.py", output_assertion="expected SECRET_42"
    )
    for _ in range(layers):
        printed = json.dumps(printed)

    assert "ECRET" not in worker_output_tail(f"{printed}\n", spec)


@pytest.mark.parametrize("change", [str, str.lower, str.upper, str.swapcase])
@pytest.mark.parametrize(
    "colon", ["&colon;", "&nbsp;&colon;", "&nbsp:", "&co\nE   lon;", "&amp;colon;"]
)
def test_a_named_character_in_any_letter_case_leaks_nothing(colon: str, change: Any) -> None:
    spec = AcceptanceCriterionSpec(
        description="ac", verify_command="check.py", output_assertion="expected:SECRET_42"
    )
    printed = change(f"expected{colon}SECRET_42")

    for padding in (0, *range(1_975, 1_995)):
        shown = worker_output_tail(f"{printed}\n" + "x" * padding, spec)
        assert "SECRET" not in shown.upper()


@pytest.mark.parametrize("prefix", ["", "E   "])
@pytest.mark.parametrize(
    "entity",
    [
        "&frac12;",
        "&FRAC12;",
        "&#189;",
        "&#0000000189;",
        f"&#{189:040};",
        f"&#x{189:040x};",
        "&#x000bd;",
    ],
)
def test_an_entity_wrapped_at_any_character_leaks_nothing(entity: str, prefix: str) -> None:
    spec = AcceptanceCriterionSpec(
        description="ac", verify_command="check.py", output_assertion="expected½ SECRET_42"
    )

    for at in range(1, len(entity)):
        printed = f"expected{entity[:at]}\n{prefix}{entity[at:]} SECRET_42\n"
        for padding in (0, *range(1_975, 1_995, 3)):
            assert "SECRET" not in worker_output_tail(printed + "x" * padding, spec)


def test_html_names_that_differ_in_case_only_read_alike() -> None:
    readings: dict[str, set[str]] = {}
    for name, char in html5.items():
        folded = unicodedata.normalize("NFKC", char).casefold()
        letters = "".join(part for part in folded if part.isalnum())
        readings.setdefault(name.casefold(), set()).add(letters)

    assert [name for name, letters in readings.items() if len(letters) > 1] == ["edot;"]
    spec = AcceptanceCriterionSpec(
        description="ac", verify_command="check.py", output_assertion="expected≑SECRET_42"
    )
    assert worker_output_tail("EXPECTED&EDOT;SECRET_42\n", spec) == ""


def test_every_letter_reads_alike_in_any_letter_case() -> None:
    def letters(text: str) -> str | None:
        return contract_redaction._normalized_contract_text(text, preserve_punctuation=False)

    changes = (str.upper, str.lower, str.title, str.casefold, str.swapcase)
    apart = []
    for code in range(0x80, sys.maxunicode + 1):
        char = chr(code)
        changed = {change(char) for change in changes} - {char}
        if unicodedata.combining(char):
            continue
        if changed and any(letters(f"x{form}x") != letters(f"x{char}x") for form in changed):
            apart.append(char)

    assert apart == []
    spec = AcceptanceCriterionSpec(
        description="ac", verify_command="check.py", output_assertion="çıktı SECRET_42"
    )
    for padding in (0, *range(1_975, 1_995)):
        assert "SECRET" not in worker_output_tail("ÇIKTI SECRET_42\n" + "0" * padding, spec)


@pytest.mark.parametrize("layers", [0, 1, 2, 3])
@pytest.mark.parametrize("change", [str, str.upper])
def test_letters_of_several_bytes_and_nested_quotes_leak_nothing(change: Any, layers: int) -> None:
    value = "Straße recount SECRET_42"
    spec = AcceptanceCriterionSpec(
        description="ac", verify_command="check.py", output_assertion=value
    )
    printed = "".join(f"\\x{byte:02x}" for byte in value[:15].encode()) + value[15:]

    for at in range(1, 60, 3):
        cut = f"{printed[:at]}\n> {printed[at:]}"
        for _ in range(layers):
            cut = json.dumps(cut)
        for padding in (0, 1_985):
            shown = worker_output_tail(f"{change(cut)}\n" + "x" * padding, spec)
            assert "SECRET" not in shown


@pytest.mark.parametrize("padding", [0, 1_989])
@pytest.mark.parametrize(
    ("value", "printed"),
    [
        ("expected & E result SECRET_42", "expected &\nE result%2\nE   0SECRET_42"),
        ("Expected: SECRET_42", "Expected:%2\nE%200SECRET_42"),
        ("Expected: SECRET_42", "Expected:%2\n&gt; %45\\x200SECRET_42"),
        ("expected SECRET_42", "expected%2\nE\n   0SECRET_42"),
        ("expected SECRET_42", "expe\nE\n   cted SECRET_42"),
        ("expected SECRET_42", "expected&#3%32;SECRET_42"),
        ("expect SECRET_42", "expect&\n%2545%2520#32;SECRET_42"),
        ("expect SECRET_42", "expect%2\nE%2525200SECRET_42"),
        ("a E & b SECRET_42", "a%2\nE   0E &\n> b%2\n- - 0SECRET_42"),
        ("run \\\ntest SECRET_42", "run \\\ntest\\\n> x20SECRET_42"),
        ("100% ab c SECRET_42", "100%\nab%\n> 20c\\x\nE E 20SECRET_42"),
    ],
)
def test_each_cut_has_a_reading_of_its_own(value: str, printed: str, padding: int) -> None:
    spec = AcceptanceCriterionSpec(
        description="ac", verify_command="check.py", output_assertion=value
    )
    assert "SECRET" not in worker_output_tail(f"{printed}\n" + "x" * padding, spec)


def test_ordinary_line_ends_do_not_hide_the_output() -> None:
    output = "".join(
        f"coverage {n}%\nE   assert {n} == 42\ncurl \\\n  --url a &&\n  echo done\n"
        for n in range(99)
    )
    assert "assert 98 == 42" in worker_output_tail(output, SPEC)

    folders = ("backend", "features", "accounts", "deploy", "cache", "src")
    table = "".join(f"{folder}/{n}.py  12  3  75%\n" for n in range(30) for folder in folders)
    assert "src/29.py" in worker_output_tail(table, SPEC)


def test_a_change_before_the_cut_is_not_a_repeat() -> None:
    detail = "detail line\n" * 170
    login, logout = f"FAILED test_login\n{detail}", f"FAILED test_logout\n{detail}"
    assert login[-2000:] == logout[-2000:]
    assert not _log(login, logout).is_stuck(0)
    assert _log(login, login).is_stuck(0)

    # Restored from a checkpoint, only the cut end is left, which decides nothing.
    restored = AttemptLog()
    for output in (login, login):
        restored.record(0, _rejected(output[-2000:]), SPEC)
    assert not restored.is_stuck(0)


@pytest.mark.parametrize("padding", [0, 1_986])
@pytest.mark.parametrize(
    ("value", "printed"),
    [
        ("REPORT_FINAL_42.csv", r"File missing: C:\report_final_42.csv"),
        ("20items left_42", "100%20ITEMS%20left_42"),
        ("x64\\FINAL_42", r"C:\X64\final_42"),
        ("9Fabc final_42", "%C3%9FABC FINAL_42"),
        ("next line\nfoo final_42", r"'\NEXT LINE\NFOO FINAL_42'"),
        ("report & final_42", r"C:\REPORT &amp; final_42"),
        ("report final_42", r"C:%5CREPORT%20final_42"),
        ("next &#65;x final_42", r"C:\\NEXT%20%26%2365%3Bx%20final_42"),
    ],
)
def test_text_that_looks_encoded_next_to_a_value_leaks_nothing(
    value: str, printed: str, padding: int
) -> None:
    spec = AcceptanceCriterionSpec(
        description="ac", verify_command="check.py", output_assertion=value
    )
    assert worker_output_tail(f"{printed}\n" + "z" * padding, spec) == ""


@pytest.mark.parametrize(
    "value",
    [
        "Expected: +--++--+",
        "Expected: ✅❌✅❌",
        "result => [[], {}]",
        "50 %+-+-+",
        "Expected 42\\①",
        "\\42+--++--+",
    ],
)
def test_the_signs_a_value_ends_in_do_not_outlast_a_cut(value: str) -> None:
    spec = AcceptanceCriterionSpec(
        description="ac", verify_command="check.py", output_assertion=value
    )
    forms = (
        value.upper(),
        value.replace(" ", "  "),
        value[:3] + "\n> " + value[3:],
        value[:-6] + "".join(f"&#{ord(char)};" for char in value[-6:]),
        value[:-3] + "\x1b[1m" + value[-3:],
    )
    for form in forms:
        if form == value:
            continue
        for shown in range(1, 60):
            tail = worker_output_tail(f"log line\n{form}\n" + "z" * (1_999 - shown), spec)
            assert tail.strip("z\n") == ""


def test_every_reading_of_line_prefixes_is_searched() -> None:
    """Compare the single pass with trying each combination of kept characters."""
    rng = random.Random(7)
    marks = {mark: char for char, mark in contract_redaction._PREFIX_MARKS.items()}
    letters = "ew" + "".join(mark for mark, char in marks.items() if char in "EW")
    for _ in range(3_000):
        marked = "".join(rng.choice(letters) for _ in range(rng.randrange(1, 9)))
        target = "".join(rng.choice("ew") for _ in range(rng.randrange(1, 5)))
        cut = rng.randrange(len(marked) + 1)
        start = rng.randrange(len(marked) + 1)
        end = rng.randrange(start, len(marked) + 1)

        expected = False
        for kept in itertools.product((True, False), repeat=len(marked)):
            if any(not keep and char not in marks for keep, char in zip(kept, marked, strict=True)):
                continue
            places = [index for index, keep in enumerate(kept) if keep]
            shown = "".join(marks.get(marked[i], marked[i]).casefold() for i in places)
            for at in range(len(shown) - len(target) + 1):
                used = places[at : at + len(target)]
                expected |= (
                    shown.startswith(target, at)
                    and used[-1] >= cut
                    and any(not start <= index < end for index in used)
                )
        spans = [(start, end)] if end > start else []
        assert contract_redaction._altered_copy_ends_in(marked, target, spans, cut) is expected


def test_exact_copies_alone_keep_the_rest_of_the_output() -> None:
    spec = AcceptanceCriterionSpec(
        description="ac", verify_command="check.py --all", output_assertion='say "READY 42"'
    )
    lines = ["E  check.py --all", '- say "READY 42" now', "2 of 9 failed", "+ 'check.py --all'"]

    shown = worker_output_tail("\n".join(lines * 3), spec)

    assert shown.count("2 of 9 failed") == 3
    assert "check.py" not in shown and "READY" not in shown


def test_a_failure_named_before_a_long_removed_command_is_compared() -> None:
    spec = AcceptanceCriterionSpec(description="ac", verify_command="run " + "y" * 2_100)

    def failed(name: str) -> ACExecutionResult:
        output = f"FAILED {name}\n{spec.verify_command}\n"
        return _rejected(
            output[-2_000:],
            worker_output_tail=worker_output_tail(output, spec),
            output_fingerprint=output_fingerprint(output),
        )

    for second, stuck in (("test_logout", False), ("test_login", True)):
        log = AttemptLog()
        log.record(0, failed("test_login"), spec)
        log.record(0, failed(second), spec)
        assert log.is_stuck(0) is stuck


def test_a_last_message_stands_in_for_a_missing_error() -> None:
    def failed(message: str) -> ACExecutionResult:
        return ACExecutionResult(
            ac_index=0,
            ac_content="ac",
            success=False,
            final_message=message,
            outcome=ACExecutionOutcome.FAILED,
        )

    messages = ("permission denied: a.csv", "permission denied: b.csv", "permission denied: b.csv")
    log = AttemptLog()
    log.record(0, failed(messages[0]))
    log.record(0, failed(messages[1]))
    assert not log.is_stuck(0)
    assert "a.csv" in log.render_earlier(0)

    log.record(0, failed(messages[2]))
    assert log.is_stuck(0)


def test_a_last_message_shows_no_hidden_value() -> None:
    result = ACExecutionResult(
        ac_index=0,
        ac_content="ac",
        success=False,
        final_message=f"ran {SPEC.verify_command}",
        outcome=ACExecutionOutcome.FAILED,
    )
    log = AttemptLog()
    log.record(0, result, SPEC)
    log.record(0, result, SPEC)
    assert "run-hidden-check" not in log.render_earlier(0)


def test_a_verifier_reason_that_changes_is_progress() -> None:
    def failed(reason: str) -> ACExecutionResult:
        return ACExecutionResult(
            ac_index=0,
            ac_content="ac",
            success=False,
            error="evidence rejected",
            outcome=ACExecutionOutcome.FAILED,
            atomic_verifier_verdict=VerifierVerdict(
                passed=False, reasons=(reason,), failure_class="EVIDENCE_MISSING"
            ),
        )

    for second, stuck in (("missing index.html", False), ("missing report.csv", True)):
        log = AttemptLog()
        log.record(0, failed("missing report.csv"))
        log.record(0, failed(second))
        assert log.is_stuck(0) is stuck


def test_an_echo_far_before_the_tail_does_not_withhold_the_output() -> None:
    output = repr(SPEC.verify_command) + "\n" + "detail line\n" * 2000

    assert worker_output_tail(output, SPEC).count("detail line") > 100


@pytest.mark.asyncio
async def test_the_gate_redacts_the_output_before_it_cuts_it(tmp_path: Any) -> None:
    command = "python3 -c \"import sys; print(sys.argv[1] + chr(10) + 'x' * 1980); sys.exit(1)\" "
    command += "'--expect SECRET_ANSWER_42'"
    spec = AcceptanceCriterionSpec(
        description="ac", verify_command=command, output_assertion="--expect SECRET_ANSWER_42"
    )
    executor = ParallelACExecutor(
        adapter=_StubAdapter(str(tmp_path)),
        event_store=AsyncMock(),
        console=MagicMock(),
        enable_decomposition=False,
    )
    outcome = await executor._run_ac_verify_gate(spec=spec, cwd=str(tmp_path))

    assert "ANSWER_42" in outcome.output_tail
    assert outcome.worker_output_tail is not None
    assert "ANSWER_42" not in outcome.worker_output_tail
    assert "xxxx" in outcome.worker_output_tail


def test_only_the_last_two_attempts_decide() -> None:
    assert not _log("same", "same", "different").is_stuck(0)
    assert not _log("only one").is_stuck(0)


def test_the_log_shows_earlier_attempts_without_the_hidden_check() -> None:
    log = _log("run-hidden-check --strict: 10 failed", "3 failed", "1 failed")
    rendered = log.render_earlier(0)

    assert "Attempt 1 (EVIDENCE_MISSING)" in rendered
    assert "10 failed" in rendered
    assert "Attempt 2" in rendered and "3 failed" in rendered
    assert "Attempt 3" not in rendered
    assert "run-hidden-check" not in rendered
    assert _log("first").render_earlier(0) == ""


async def _dispatches(tmp_path: Any, outputs: list[str]) -> list[str]:
    executor = ParallelACExecutor(
        adapter=_StubAdapter(str(tmp_path)),
        event_store=AsyncMock(),
        console=MagicMock(),
        enable_decomposition=False,
        run_verify_commands=False,
        ac_retry_attempts=3,
    )
    prompts: list[str] = []

    async def fake_batch(**kwargs: Any) -> list[ACExecutionResult]:
        prompts.append((kwargs.get("retry_prompts") or {}).get(0, ""))
        return [_rejected(outputs[len(prompts) - 1])]

    executor._execute_ac_batch = fake_batch  # type: ignore[method-assign]
    await executor._run_batch_with_verify_and_retry(
        seed=_seed_with_specs(SPEC),
        batch_executable=[0],
        session_id="s",
        execution_id="e",
        tools=[],
        tool_catalog=None,
        system_prompt="sys",
        level_contexts=[],
        ac_retry_attempts={0: 0},
        execution_counters=None,
    )
    return prompts


@pytest.mark.asyncio
async def test_a_worker_making_progress_keeps_its_whole_budget(tmp_path: Any) -> None:
    prompts = await _dispatches(
        tmp_path,
        [
            "diff /project/tmp/tmp.expected",
            "diff /project/tmp/tmp.received",
            "2 failed",
            "1 failed",
        ],
    )

    assert len(prompts) == 4
    assert "### Earlier attempts" not in prompts[1]
    assert "tmp.expected" in prompts[2] and "tmp.received" in prompts[2]
    assert "tmp.expected" in prompts[3] and "tmp.received" in prompts[3]


@pytest.mark.asyncio
async def test_a_stuck_worker_still_stops_early(tmp_path: Any) -> None:
    prompts = await _dispatches(tmp_path, ["9 failed in 1.2s", "9 failed in 3.4s"])

    assert len(prompts) == 2


@pytest.mark.asyncio
async def test_a_path_that_stops_matching_keeps_the_retries(tmp_path: Any) -> None:
    root = "/tmp/pytest-of-user/pytest-"
    for head in (f"root={root}3", f"expected {root}3/test_copy0/file"):
        changing = [f"{head}\nactual {root}{run}/test_copy0/file" for run in (3, 4, 3, 4)]
        assert len(await _dispatches(tmp_path, changing)) == 4


@pytest.mark.asyncio
async def test_only_a_repeated_failure_asks_for_another_approach(tmp_path: Any) -> None:
    changing = await _dispatches(tmp_path, ["9 failed", "5 failed", "2 failed", "1 failed"])

    assert not any("Change of Approach" in prompt for prompt in changing)


def test_a_model_change_after_a_repeated_failure_carries_the_directive() -> None:
    log = _log("9 failed", "9 failed")
    result = _rejected("9 failed")

    prompt = build_ac_retry_prompt(
        failure_class="EVIDENCE_MISSING",
        outcome=result.verify_gate_outcome,
        result=result,
        ac_content="ac",
        is_repeated_failure=log.is_stuck(0),
        spec=SPEC,
    )

    assert "Change of Approach" in prompt
