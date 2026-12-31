"""Auto must retain the user's scope and distinguish interview drafts from receipts."""

from __future__ import annotations

from dataclasses import replace

from ouroboros.auto.answer_binding import answer_provenance
from ouroboros.auto.answer_text import answer_problems
from ouroboros.auto.answerer import AutoAnswerer
from ouroboros.auto.investigator import Investigation, default_answer, not_found_answer
from ouroboros.auto.ledger import SeedDraftLedger
from ouroboros.auto.ledger_seed import (
    partial_seed_from_evidence,
    synthesize_seed_from_ledger,
    with_ledger_carryover,
)
from ouroboros.auto.requester import requester_answer
from ouroboros.core.seed import RequesterAnswer, ac_texts
from ouroboros.core.seed_contract import SeedContract
from ouroboros.core.seed_contract_prompt import (
    render_seed_contract_for_execution,
    render_sourced_objective,
)

GOAL = """검증 결과를 출력한다.
Actor is 운영자.
Inputs are 원본.
Outputs are 기록.
Runtime context is offline.
Constraints are
- --offline 플래그 유지
- .history 파일 수정 금지
- -5 이하에서 중지
Non-goals are network.
Acceptance criteria are
- --dry-run 시 원본 유지
- .out 파일이 없어야 함
- -10 입력을 거부함
Verification plan is 원본과 결과를 비교.
Failure modes are 누락."""


def test_subject_named_requester_does_not_confirm_a_draft() -> None:
    question = "Which acceptance criteria should Requester satisfy?"
    ledger = SeedDraftLedger.from_goal(GOAL)
    answerer = AutoAnswerer()
    draft = answerer.answer(question, ledger)
    answerer.apply(draft, ledger, question=question, asked=question)

    seed = synthesize_seed_from_ledger(ledger)
    assert seed.requester_answers == ()
    assert seed.open_questions == (question,)
    prompt = render_seed_contract_for_execution(SeedContract.from_seed(seed))
    assert "## Requester answers (confirmed)" not in prompt

    reply = requester_answer(draft, "결과는 표만.", 2, question=question)
    answerer.apply(reply, ledger, question=question, asked=question)
    carried = with_ledger_carryover(seed, ledger)
    assert carried.requester_answers == (RequesterAnswer(question=question, answer=reply.text),)
    assert carried.open_questions == ()


def test_subject_named_repo_fact_does_not_make_an_unknown_or_reply_evidence() -> None:
    question = "Which acceptance criteria should repo_fact satisfy?"
    ledger = SeedDraftLedger.from_goal("표를 갱신한다.")
    answerer = AutoAnswerer()
    draft = answerer.answer(question, ledger)
    unknown = not_found_answer(draft, Investigation("not_found"), question, 1)
    answerer.apply(unknown, ledger, question=question, asked=question)
    seed = partial_seed_from_evidence(ledger, reason="test")
    assert seed.repo_facts == ()
    assert seed.open_questions == (question,)

    pending = default_answer(draft, Investigation("not_found"), question, 2)
    reply = requester_answer(pending, "기존 행은 유지한다.", 2, question=question)
    answerer.apply(reply, ledger, question=question, asked=question)
    carried = with_ledger_carryover(seed, ledger)
    assert carried.repo_facts == ()
    assert carried.requester_answers == (RequesterAnswer(question=question, answer=reply.text),)
    assert carried.open_questions == ()


def test_repeated_correction_remains_last_in_deduplicated_receipts() -> None:
    question = "Which acceptance criteria should Export satisfy?"
    ledger = SeedDraftLedger.from_goal(GOAL)
    answerer = AutoAnswerer()
    draft = answerer.answer(question, ledger)
    first, second = "결과는 표만.", "결과는 차트만."
    for i, answer in enumerate((first, second), 1):
        reply = requester_answer(draft, answer, i, question=question)
        answerer.apply(reply, ledger, question=question, asked=question)
    prior = synthesize_seed_from_ledger(ledger)
    assert [pair.answer for pair in prior.requester_answers] == [first, second]

    reply = requester_answer(draft, first, 3, question=question)
    answerer.apply(reply, ledger, question=question, asked=question)
    for seed in (synthesize_seed_from_ledger(ledger), with_ledger_carryover(prior, ledger)):
        assert [pair.answer for pair in seed.requester_answers] == [second, first]
        assert with_ledger_carryover(seed, ledger).requester_answers == seed.requester_answers


def test_explicit_bullets_preserve_literal_prefixes_in_seed_and_worker_scope() -> None:
    ledger = SeedDraftLedger.from_goal(GOAL)
    constraints = ("--offline 플래그 유지", ".history 파일 수정 금지", "-5 이하에서 중지")
    criteria = ("--dry-run 시 원본 유지", ".out 파일이 없어야 함", "-10 입력을 거부함")
    for seed in (
        synthesize_seed_from_ledger(ledger),
        partial_seed_from_evidence(ledger, reason="test"),
    ):
        assert seed.constraints == (*constraints, "Non-goal: network")
        assert ac_texts(seed.acceptance_criteria) == criteria
        scope = with_ledger_carryover(seed, ledger).sourced_scope
        assert scope is not None
        assert scope.goal == GOAL
        assert scope.constraints == seed.constraints
        assert scope.acceptance_criteria == criteria


def test_repeated_steps_keep_their_positions_in_seed_and_worker_scope() -> None:
    brief = GOAL.partition("Acceptance criteria are")[0]
    ledger = SeedDraftLedger.from_goal(
        f"{brief}Acceptance criteria are\n"
        "- Run the smoke test\n- Restart the service\n- Run the smoke test\n"
        "Verification plan is inspect output. Failure modes are missing."
    )
    expected = ("Run the smoke test", "Restart the service", "Run the smoke test")
    for seed in (
        synthesize_seed_from_ledger(ledger),
        partial_seed_from_evidence(ledger, reason="test"),
    ):
        assert ac_texts(seed.acceptance_criteria) == expected
        scope = with_ledger_carryover(seed, ledger).sourced_scope
        assert scope is not None
        assert scope.acceptance_criteria == expected
        assert render_sourced_objective(scope).splitlines() == [
            "1. Run the smoke test",
            "2. Restart the service",
            "3. Run the smoke test",
        ]


def test_copied_ledger_entries_do_not_duplicate_the_whole_sequence() -> None:
    ledger = SeedDraftLedger.from_goal(
        "Validate service. Constraints are\n- Stay offline\n- Stay offline\n"
        "Acceptance criteria are\n* Check status\n* Check status\n* Record results"
    )
    original = ledger.sections["acceptance_criteria"].entries[0]
    ledger.add_entry("acceptance_criteria", replace(original, key="acceptance_criteria.copy"))
    restored = SeedDraftLedger.from_dict(ledger.to_dict())
    seed = partial_seed_from_evidence(restored, reason="test")
    assert ac_texts(seed.acceptance_criteria) == ("Check status", "Check status", "Record results")
    assert seed.constraints.count("Stay offline") == 1


def test_choice_stays_one_requirement_in_seed_and_worker_scope() -> None:
    choices = "Exactly one of the following\n- Export CSV\n- Export JSON"
    brief = GOAL.partition("Acceptance criteria are")[0]
    ledger = SeedDraftLedger.from_goal(
        f"{brief}Acceptance criteria are {choices}\n"
        "Verification plan is inspect output. Failure modes are missing."
    )
    for seed in (
        synthesize_seed_from_ledger(ledger),
        partial_seed_from_evidence(ledger, reason="test"),
    ):
        assert ac_texts(seed.acceptance_criteria) == (choices,)
        scope = with_ledger_carryover(seed, ledger).sourced_scope
        assert scope is not None
        assert scope.acceptance_criteria == (choices,)
        assert render_sourced_objective(scope) == choices


def test_option_clauses_stay_under_their_constraint() -> None:
    choices = "Select one:\n- CSV; include a header\n- JSON; omit nulls"
    ledger = SeedDraftLedger.from_goal(f"Prepare report. Constraints are {choices}")
    seed = partial_seed_from_evidence(ledger, reason="test")
    assert choices in seed.constraints


def test_nested_choice_does_not_absorb_sibling_requirements() -> None:
    choices = "다음 중 하나만 선택:\n * CSV\n * JSON"
    ledger = SeedDraftLedger.from_goal(
        f"Prepare report. Acceptance criteria are\n- Preserve inputs\n- {choices}\n- Record the result"
    )
    seed = partial_seed_from_evidence(ledger, reason="test")
    assert ac_texts(seed.acceptance_criteria) == ("Preserve inputs", choices, "Record the result")


def test_explicit_plan_preempts_generic_assumptions_without_reclassifying_answers() -> None:
    ledger = SeedDraftLedger.from_goal(GOAL.replace("\n- ", " "))
    answerer = AutoAnswerer()
    for question in ("How should we verify success?", "What else?"):
        draft = answerer.answer(question, ledger)
        assert answer_problems(draft.text, "ko") == []
        assert answer_provenance(draft) == "assumption"
        for _, entry in draft.ledger_updates:
            assert not entry.binds_seed
            assert answer_problems(entry.value, "ko") == []
            assert ".history" not in entry.value
        answerer.apply(draft, ledger, question=question, asked=question)
    seed = synthesize_seed_from_ledger(ledger)
    assert seed.exit_conditions[0].evaluation_criteria == "원본과 결과를 비교"
    assert set(seed.open_questions) == {"How should we verify success?", "What else?"}


def test_copies_across_sections_do_not_reorder_unrelated_replies() -> None:
    ledger = SeedDraftLedger.from_goal(GOAL)
    answerer = AutoAnswerer()
    questions = ("What else?", "Should users be able to export their results?")
    for i, question in enumerate(questions, 1):
        draft = answerer.answer(question, ledger)
        reply = requester_answer(draft, f"답변 {i}", i, question=question)
        answerer.apply(reply, ledger, question=question, asked=question)
    seed = synthesize_seed_from_ledger(ledger)
    assert tuple(pair.question for pair in seed.requester_answers) == questions


def test_numbered_steps_without_section_labels_do_not_imply_command_line_checks() -> None:
    for language, goal in (
        ("ko", "다음 순서대로 해 주세요.\n1. 원본을 보존해 주세요.\n2. 사본만 정리해 주세요."),
        ("en", "In this order:\n1. Keep the original.\n2. Organize the copy."),
        ("ja", "次の順番で行う。\n1. 原本を保管する。\n2. コピーを整理する。"),
        ("zh", "按顺序执行。\n1. 保留原件。\n2. 整理副本。"),
        ("ru", "По порядку.\n1. Сохраните оригинал.\n2. Обработайте копию."),
    ):
        ledger = SeedDraftLedger.from_goal(goal)
        for question in ("How should we verify success?", "What else?"):
            draft = AutoAnswerer().answer(question, ledger)
            assert answer_provenance(draft) == "assumption"
            for _, entry in draft.ledger_updates:
                assert answer_problems(entry.value, language) == []
                assert "stdout" not in entry.value
                assert "exit code" not in entry.value
        assert "acceptance_criteria" in ledger.open_gaps()


def test_legacy_evidence_backed_entries_never_turn_into_constraints() -> None:
    from ouroboros.auto.ledger import LedgerEntry

    ledger = SeedDraftLedger.from_goal("기존 형식 유지")
    for key, value, source in (
        ("constraints.feature.repo_fact.1", "기존 형태", "repo_fact"),
        ("constraints.release.requester", "일정은 미정", "user_preference"),
    ):
        ledger.add_entry("constraints", LedgerEntry(key, value, source, 0.9, "inferred"))
    seed = partial_seed_from_evidence(ledger, reason="test")
    assert "기존 형태" not in seed.constraints
    assert "일정은 미정" not in seed.constraints


def test_corrections_follow_interview_rounds_even_when_topics_are_in_reverse_order() -> None:
    ledger = SeedDraftLedger.from_goal(GOAL)
    answerer = AutoAnswerer()
    responses = [
        ("How should we verify success?", "한국어만"),
        ("What else?", "정정. 영어도 포함"),
    ]
    for number, (question, text) in enumerate(responses, 1):
        reply = requester_answer(answerer.answer(question, ledger), text, number, question=question)
        answerer.apply(reply, ledger, question=question, asked=question)
    restored = SeedDraftLedger.from_dict(ledger.to_dict())
    seed = synthesize_seed_from_ledger(restored)
    assert [(r.question, r.answer) for r in seed.requester_answers] == responses


def test_indented_list_keeps_its_siblings_and_nested_options() -> None:
    ledger = SeedDraftLedger.from_goal(
        "Export data. Acceptance criteria are\n"
        "  - Preserve inputs\n"
        "  - Exactly one of the following\n"
        "    - Export CSV\n"
        "    - Export JSON\n"
        "  - Record the result"
    )
    seed = partial_seed_from_evidence(ledger, reason="test")
    assert ac_texts(seed.acceptance_criteria) == (
        "Preserve inputs",
        "Exactly one of the following\n - Export CSV\n - Export JSON",
        "Record the result",
    )
