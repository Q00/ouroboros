"""Bounded prompt helpers for interview subagent dispatch."""

INTERVIEW_SYSTEM_PROMPT_MAX_CHARS = 3_200


def bounded_system_prompt(text: str) -> str:
    """Preserve opening and closing rules while bounding long instructions."""
    if len(text) <= INTERVIEW_SYSTEM_PROMPT_MAX_CHARS:
        return text
    # Keep evidence separate from decisions even when the examples no longer fit.
    # Shorten the repeated breadth examples before dropping context boundaries.
    compacted = text
    for section, following, replacement in (
        ("BROWNFIELD CONTEXT", "QUESTIONING STRATEGY", ""),
        (
            "BREADTH CONTROL",
            "HARD FACTS BEFORE CLOSURE",
            "\n## BREADTH CONTROL\n"
            "- Track every requested outcome, constraint and unresolved decision. Revisit "
            "neglected threads. Apply user corrections only where they change earlier answers.\n"
            "- Questions, proposals, assumptions and observations do not establish intent.\n",
        ),
        ("CONTEXT BOUNDARIES", "RESPONSE FORMAT", ""),
    ):
        start = compacted.find(f"\n## {section}\n")
        end = compacted.find(f"\n## {following}\n", start + 1)
        if start >= 0 and end - start > len(replacement):
            compacted = compacted[:start] + replacement + compacted[end:]
        if len(compacted) <= INTERVIEW_SYSTEM_PROMPT_MAX_CHARS:
            return compacted
    marker = "\n[truncated]\n"
    available = INTERVIEW_SYSTEM_PROMPT_MAX_CHARS - len(marker)
    # Calibration is appended after the closure rules. When it alone overflows,
    # shorten its middle (the term list), keeping the level and final wording rule.
    boundary = compacted.find("\n\nSession-local interview language calibration ")
    core = boundary if 0 < boundary < available else 0
    head_chars = core + (available - core) * 3 // 4
    tail_chars = available - head_chars
    return f"{compacted[:head_chars].rstrip()}{marker}{compacted[-tail_chars:].lstrip()}"
