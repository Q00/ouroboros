"""Regression tests for the prefix-aware completion-signal gate.

The auto driver's ``_feature_acceptance_answer`` echoes the LLM question text
into its answer. When the LLM emits closing-mode phrasing such as "no remaining
ambiguity", the echoed phrase used to trip ``_is_interview_completion_signal``
inside ``InterviewHandler.handle`` and drive the shortfall branch, which in
turn produced a ``Cannot record answer - the previous round is already
answered`` deadlock in ``ooo auto``.

These tests pin the contract: only ``[from-user]`` and prefix-less answers
represent human intent to close. ``[from-auto]`` / ``[from-code]`` /
``[from-research]`` answers MUST return False regardless of their text.
"""

from __future__ import annotations

import pytest

from ouroboros.mcp.tools.authoring_handlers import _is_interview_completion_signal


@pytest.mark.parametrize(
    "answer",
    [
        "done",
        "DONE",
        "  done  ",
        "complete",
        "no ambiguity remains",
        "ready for seed generation",
        "Please create the seed",
        "Yes, generate seed",
        "Everything is settled. Please close the interview",
        "No more questions, generate seed",
        "I am ready to generate the seed now",
        "[from-user] done",
        "[from-user][refined] No remaining ambiguity",
        "[from-user][refined][closure] 지금까지의 합의로 Seed를 생성한다.",
    ],
)
def test_human_typed_completion_intent_still_signals(answer: str) -> None:
    """Raw user input and ``[from-user]`` answers preserve the original heuristic."""
    assert _is_interview_completion_signal(answer) is True


@pytest.mark.parametrize(
    "answer",
    [
        "[from-auto][conservative_default] Acceptance for r3 must cover the requested "
        "behavior; there is no remaining ambiguity to reduce.",
        "[from-auto][assumption] Assume a single local user; ready for seed generation.",
        "[from-auto] done",
        "[from-code] auth uses JWT; no remaining ambiguity to reduce",
        "[from-code][auto-confirmed] Python 3.12, FastAPI (pyproject.toml)",
        "[from-research] Stripe rate limit is 100 rps; ready for seed generation",
    ],
)
def test_driver_and_factual_prefixes_never_signal_completion(answer: str) -> None:
    """Driver and fact-source prefixes never represent user closure intent.

    Regression for the ``ooo auto`` deadlock where the auto driver's
    acceptance template echoed the LLM question into the answer, accidentally
    matching the human-intent heuristic and shunting the round into the
    shortfall branch (state.rounds left with an unanswered placeholder).
    """
    assert _is_interview_completion_signal(answer) is False


def test_none_answer_returns_false() -> None:
    """A None answer must short-circuit before any string slicing."""
    assert _is_interview_completion_signal(None) is False


def test_empty_string_returns_false() -> None:
    """An empty string has no completion intent."""
    assert _is_interview_completion_signal("") is False


def test_leading_whitespace_does_not_bypass_prefix_guard() -> None:
    """Whitespace before the prefix must not allow ``[from-auto]`` to trip the heuristic."""
    answer = "   [from-auto] no remaining ambiguity"
    assert _is_interview_completion_signal(answer) is False


@pytest.mark.parametrize(
    "answer",
    [
        "[From-Auto] no remaining ambiguity",
        "[FROM-AUTO] done",
        "[From-Code] done",
        "[FROM-RESEARCH] ready for seed generation",
    ],
)
def test_prefix_guard_is_case_insensitive(answer: str) -> None:
    """Prefix case must not weaken the guard.

    If a future caller (or typo) emits ``[From-Auto]`` instead of the canonical
    lowercase form, the guard must still block — otherwise the same shortfall
    trigger reopens under a trivial case variation.
    """
    assert _is_interview_completion_signal(answer) is False


@pytest.mark.parametrize(
    "answer",
    [
        "[from-user] not done",
        "[from-user] don't close",
        "[from-user][refined] 아직 인터뷰를 계속한다.",
        "[from-user][refined] まだインタビューを続ける。",
    ],
)
def test_negation_or_unmarked_non_english_text_does_not_signal_completion(answer: str) -> None:
    """Negations and unmarked natural-language content remain non-terminal."""
    assert _is_interview_completion_signal(answer) is False


@pytest.mark.parametrize(
    "answer",
    [
        "[from-auto][safe-default-synthesis]",
        "[from-auto][safe-default-synthesis] acceptance criteria remain unknown",
        "[from-auto][safe-default-synthesis] do not close",
        "Yes. The task has two statuses: Open. Done.",
        "The task has two statuses: Open. Done.",
        "Do not generate the seed. Create seed.",
        'The label is "Generate the seed".',
        "Create a seed catalog for gardeners",
        "The app should generate the seed data automatically",
        "Don't generate the seed yet",
        "The customer can close the interview window",
        "The status label should read done",
        "정원에서 씨앗 목록을 생성합니다",
        "種のカタログを作成する",
    ],
)
def test_requirement_text_is_not_an_interview_completion_command(answer: str) -> None:
    assert not _is_interview_completion_signal(answer)
