"""Translate optional design proposals into non-binding Seed assumptions."""

from collections.abc import Sequence
import json
import re

from ouroboros.bigbang.acceptance_criteria_parsing import _reject_duplicate_json_keys

# Use the same contract for the first extraction and a format repair.
DESIGN_RULES = """\
ASSUMPTIONS rule: Ground constraints and acceptance criteria in the initial request and user decisions.
Put guesses in ASSUMPTIONS, a single-line JSON array of strings or [] for none.
Never reconstruct a withheld answer in any field.
DESIGN_PLAN rule: Within those outcomes, constraints and exclusions, freely design a coherent
approach for open or delegated choices. Keep the user's full ambition. Omit rejected ideas,
unrelated changes and choices that need new permission. Never add a criterion to fit an idea.
Use a single-line JSON array or [] if nothing is open. Each object has exactly three fields:
criterion (1-based integer indexing an existing ACCEPTANCE_CRITERIA entry), approach and
tradeoff (nonblank single-line strings). Only these non-binding suggestions go in DESIGN_PLAN."""

DESIGN_PLAN_TEMPLATE = (
    'DESIGN_PLAN: [{"criterion": 1, "approach": "<concrete choice>", '
    '"tradeoff": "<benefit and cost>"}]'
)


_DESIGN_ASSUMPTION_RE = re.compile(r"Design option for AC (\d+) — ")


def design_assumptions(raw: str, *, criterion_count: int) -> tuple[str, ...]:
    """Require an existing outcome for each proposal, without editing that outcome."""
    try:
        entries = json.loads(raw, object_pairs_hook=_reject_duplicate_json_keys)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"Invalid DESIGN_PLAN JSON: {exc}") from exc
    if not isinstance(entries, list):
        raise ValueError("DESIGN_PLAN must be a JSON array")

    assumptions = []
    for index, entry in enumerate(entries, start=1):
        label = f"DESIGN_PLAN entry {index}"
        if not isinstance(entry, dict) or entry.keys() != {"criterion", "approach", "tradeoff"}:
            raise ValueError(f"{label} requires exactly criterion, approach and tradeoff")
        criterion = entry["criterion"]
        if type(criterion) is not int or not 1 <= criterion <= criterion_count:
            raise ValueError(f"{label} must reference a criterion from 1 to {criterion_count}")
        for field in ("approach", "tradeoff"):
            value = entry[field]
            if not isinstance(value, str) or not value.strip() or value.splitlines() != [value]:
                raise ValueError(f"{label} {field} must be a nonblank single-line string")
        assumptions.append(
            f"Design option for AC {criterion} — {entry['approach'].strip()} "
            f"(trade-off: {entry['tradeoff'].strip()})"
        )
    return tuple(assumptions)


def renumber_design_assumptions(
    assumptions: Sequence[str], kept_criteria: Sequence[int]
) -> tuple[str, ...]:
    """Follow the criteria that were kept; drop proposals for a removed criterion."""
    renumbered = []
    for text in assumptions:
        match = _DESIGN_ASSUMPTION_RE.match(text)
        if match is None:
            renumbered.append(text)
        elif (old := int(match[1])) in kept_criteria:
            number = kept_criteria.index(old) + 1
            renumbered.append(f"{text[: match.start(1)]}{number}{text[match.end(1) :]}")
    return tuple(renumbered)
