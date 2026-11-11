"""Recognize explicit interview completion signals."""

import re

_INTERVIEW_COMPLETION_SIGNALS = {
    "done",
    "complete",
    "stop",
    "enough",
    "generate seed",
    "create seed",
    "seed",
}

_INTERVIEW_COMPLETION_PHRASES = (
    "close the interview",
    "close interview",
    "close now",
    "mark the interview complete",
    "mark interview complete",
    "generate the seed",
    "create the seed",
    "seed generation",
    "ready for seed generation",
    "hand off for seed generation",
    "no remaining ambiguity",
    "no ambiguity remains",
    "no ambiguity left",
)
_INTERVIEW_STRUCTURED_COMPLETION_PREFIX = "[from-user][refined][closure]"

_INTERVIEW_COMPLETION_NEGATIONS = (
    "not done",
    "not complete",
    "not enough",
    "not ready",
    "do not close",
    "dont close",
    "don't close",
)


def _normalize_interview_answer(answer: str) -> str:
    """Normalize interview answers for lightweight intent matching."""
    return " ".join(re.findall(r"[a-z0-9']+", answer.lower()))


def _is_safe_default_synthesis_completion(answer: str | None) -> bool:
    """Return True for the auto driver's auditable safe-default close signal."""
    return bool(
        answer is not None
        and answer.lstrip().lower().startswith("[from-auto][safe-default-synthesis]")
    )


def _is_interview_completion_signal(answer: str | None) -> bool:
    """Return True when the answer explicitly asks to end the interview.

    Only ``[from-user]`` and prefix-less answers represent human intent to close.
    The one deterministic non-human exception is the auto driver's
    ``[from-auto][safe-default-synthesis]`` payload, which is emitted only after
    the driver has already accepted auditable safe defaults for the remaining
    required gaps and must close the persisted interview in the same turn.

    The auto driver's ordinary ``_feature_acceptance_answer`` echoes the LLM question into
    its answer text, which can accidentally include phrases like "no remaining
    ambiguity" and trip the shortfall branch. Gate the heuristic by prefix so
    ``[from-auto]`` / ``[from-code]`` / ``[from-research]`` answers — which carry
    facts or auto-generated fillers, not user intent — never enter completion.

    If a new ``[from-<source>]`` prefix is introduced in
    ``skills/interview/SKILL.md`` (or the LLM-facing prompt at
    ``bigbang/interview.py``), audit whether that source represents direct human
    intent and update the guard below — otherwise it is silently default-denied,
    which is safe (the user can still close with a prefix-less ``"done"``) but
    may surprise callers.
    """
    if answer is None:
        return False

    stripped = answer.lstrip().lower()
    # Auto-generated answers normally must not express user intent to close, but
    # the safe-default finalizer is the one deterministic exception: the auto
    # driver has already decided the remaining required gaps are conservative
    # defaults and now needs the persisted interview session to close in the
    # same turn that records those defaults.  Keep this allowance tied to the
    # explicit synthesis tag so ordinary ``[from-auto]`` answers remain guarded.
    allow_auto_safe_default_completion = _is_safe_default_synthesis_completion(answer)
    if (
        stripped.startswith("[from-")
        and not stripped.startswith("[from-user]")
        and not allow_auto_safe_default_completion
    ):
        return False

    if stripped.startswith(_INTERVIEW_STRUCTURED_COMPLETION_PREFIX):
        return True

    normalized = _normalize_interview_answer(answer)
    if not normalized:
        return False

    if normalized in _INTERVIEW_COMPLETION_SIGNALS:
        return True

    if any(phrase in normalized for phrase in _INTERVIEW_COMPLETION_NEGATIONS):
        return False

    if any(phrase in normalized for phrase in _INTERVIEW_COMPLETION_PHRASES):
        return True

    tokens = set(normalized.split())
    if {"close", "interview"} <= tokens:
        return True
    if "seed" in tokens and tokens.intersection({"generate", "create", "ready"}):
        return True
    if "ambiguity" in tokens and "no" in tokens and tokens.intersection({"remaining", "left"}):
        return True
    return normalized.endswith(" done") or normalized == "done"
