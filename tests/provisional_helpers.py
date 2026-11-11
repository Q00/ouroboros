"""Explicit approved proposal fixtures; no historical flag is treated as consent."""

from ouroboros.bigbang.provisional_result import present_result


def proposal(quote="Create a report."):
    return {
        "picture": "Report example: Category | Total\nFood | 10\nTotal | 10\nThe report includes a totals table.",
        "user_statements": [quote],
        "acceptance_criteria": [],
        "model_assumptions": ["A textual table is a sufficient first representation."],
        "unresolved": [],
        "feasibility_basis": "Totals can be calculated from supplied records; actual input access is not verified.",
        "minimum_scope_basis": "One table and one total cover the stated outcome; charts are excluded.",
    }


def approve_fixture(state):
    record = present_result(state, proposal(state.initial_context))
    state.provisional_responses.append(
        {
            "version": record["version"],
            "digest": record["digest"],
            "decision": "approve",
            "answer": f"approve v{record['version']}",
        }
    )
    return state
