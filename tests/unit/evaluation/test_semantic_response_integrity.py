"""Semantic verdicts must be unambiguous and cite only supplied text items."""

import json

import pytest

from ouroboros.evaluation.semantic import parse_semantic_response

_VERDICT = {
    "score": 0.9,
    "ac_compliance": True,
    "goal_alignment": 1.0,
    "drift_score": 0.0,
    "uncertainty": 0.0,
    "reasoning": "검증 결과",
}


@pytest.mark.parametrize(
    "extra",
    [
        '"ac_compliance":false',
        r'"ac_\u0063ompliance":false',
        '"evidence":["failed"],"evidence":["passed"]',
        '"metadata":{"private_note":1,"private_note":2}',
    ],
)
def test_duplicate_keys_cannot_overwrite_an_evaluation(extra: str) -> None:
    payload = "{" + extra + "," + json.dumps(_VERDICT)[1:]
    result = parse_semantic_response(f"```json\n{payload}\n```")
    assert result.is_err
    assert result.error.field == "response"
    assert "duplicate" in result.error.message
    assert "private_note" not in result.error.message
    assert result.error.value is None


def test_array_of_field_names_cannot_be_used_as_an_object() -> None:
    result = parse_semantic_response(json.dumps(list(_VERDICT)))
    assert result.is_err
    assert result.error.field == "response"


@pytest.mark.parametrize("field", ["questions_used", "evidence"])
@pytest.mark.parametrize(
    "value",
    ["none", "", {"claim": "passed"}, None, False, 0, ["ok", 1], [True], [None], [{}], [[]]],
)
def test_invalid_transparency_fields_are_not_converted_to_evidence(
    field: str, value: object
) -> None:
    result = parse_semantic_response(json.dumps({**_VERDICT, field: value}))
    assert result.is_err
    assert result.error.field == field


def test_optional_transparency_stays_compatible_with_old_and_multilingual_responses() -> None:
    legacy = parse_semantic_response(json.dumps(_VERDICT))
    assert legacy.is_ok
    assert legacy.value.questions_used == legacy.value.evidence == ()

    response = {
        **_VERDICT,
        "questions_used": [],
        "evidence": ["   ", " 두 항목 확인 ", "한 항목 미검증"],
    }
    result = parse_semantic_response(json.dumps(response, ensure_ascii=False))
    assert result.is_ok
    assert result.value.questions_used == ()
    assert result.value.evidence == ("두 항목 확인", "한 항목 미검증")
