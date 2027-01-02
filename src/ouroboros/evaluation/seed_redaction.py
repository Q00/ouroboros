"""Keep a Seed's verification values out of evaluation evidence.

An evaluation report can reach a worker, and a worker must not see the commands
and outputs it is graded against, whichever criterion declares them.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from ouroboros.core.seed import AcceptanceCriterionSpec

_TAIL_CHARS = 500
# Beyond this the output is not shown; the verdict still counts.
_MAX_REDACTED_CHARS = 200_000


def hidden_seed_values(criteria: Iterable[object]) -> tuple[str, ...]:
    """Every verification command and expected output that ``criteria`` declare."""
    return tuple(
        dict.fromkeys(
            value
            for spec in criteria
            if isinstance(spec, AcceptanceCriterionSpec)
            for value in (spec.verify_command, spec.output_assertion)
            if value
        )
    )


def readable_tail(output: str, hidden: Sequence[str]) -> str:
    """The end of ``output``, or nothing when it repeats a hidden value in any form.

    Cutting values out instead can leave part of one that overlaps another.
    """
    from ouroboros.orchestrator.contract_redaction import (
        contains_transformed_hidden_contract_value,
        contains_unsupported_terminal_control,
        hidden_contract_variants,
    )
    from ouroboros.orchestrator.decomposition_policy import redact_and_truncate_text

    if (
        len(output) > _MAX_REDACTED_CHARS
        or contains_unsupported_terminal_control(output)
        or any(value in output for value in hidden_contract_variants(hidden))
        or contains_transformed_hidden_contract_value(output, hidden)
    ):
        return ""
    readable = redact_and_truncate_text(output, max_chars=len(output) + 1_000)
    return readable[-_TAIL_CHARS:]
