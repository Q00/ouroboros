"""Plugin interview history and instructions at the point of dispatch."""

import pytest

from ouroboros.agents.loader import load_agent_prompt
from ouroboros.bigbang.answer_provenance import declare_provenance
from ouroboros.bigbang.interview import InterviewState
from ouroboros.interview_calibration import infer_interview_calibration
from ouroboros.mcp.tools.interview_prompt import INTERVIEW_SYSTEM_PROMPT_MAX_CHARS
from ouroboros.mcp.tools.interview_transcript import _format_interview_transcript
from ouroboros.mcp.tools.subagent import build_generate_seed_subagent, build_interview_subagent


def test_plugin_resume_before_first_answer_keeps_initial_request() -> None:
    state = InterviewState(
        interview_id="iv",
        initial_context="메뉴와 안내문을 준비해 주세요. 배달 제외. Keep both bilingual.",
    )
    prompt = build_interview_subagent(
        session_id=state.interview_id,
        action="resume",
        transcript=_format_interview_transcript(state),
    ).prompt
    assert state.initial_context in prompt
    assert "**A1:**" not in prompt


@pytest.mark.parametrize(
    ("question", "answer"),
    [("Format?", "Markdown."), ("May we publish it publicly?", "No.")],
)
def test_resume_keeps_both_ends_of_brief_and_prior_question(question: str, answer: str) -> None:
    brief = (
        "Write the monthly report. " + "Include unit numbers. " * 8 + "Draft only. Do not publish."
    )
    state = InterviewState(interview_id="iv", initial_context=brief)
    state.record_answer(question, answer)
    state.record_answer("Audience?", "Staff.")
    prompt = build_interview_subagent(
        session_id="iv", action="resume", transcript=_format_interview_transcript(state)
    ).prompt
    history = prompt.split("## Conversation History\n", 1)[1].split("**Q2:**", 1)[0].rstrip()
    assert len(history) <= 200
    assert "Write the monthly report." in history and "Draft only. Do not publish." in history
    assert "[truncated]" in history
    assert f"**Q1:** {question}\n**A1:** {answer}" in history
    assert "**Q2:** Audience?\n**A2:** Staff." in prompt


@pytest.mark.parametrize(
    ("earlier_length", "question", "requester"),
    [
        (175, "May we publish?", False),
        (300, "May we publish?", False),
        (300, "May we publish?", True),
        (
            300,
            "May we publish the full report to everyone outside this organization without review?",
            True,
        ),
    ],
)
def test_resume_reserves_the_latest_decision_pair_before_older_answers(
    earlier_length: int, question: str, requester: bool
) -> None:
    state = InterviewState(interview_id="iv", initial_context="Draft only.")
    state.record_answer("Background?", "x" * earlier_length)
    decision = state.record_answer(question, "No.")
    if requester:
        declare_provenance(decision, {"answer_provenance": "requester"})
    state.record_answer("Format?", "Markdown.")
    prompt = build_interview_subagent(
        session_id="iv", action="resume", transcript=_format_interview_transcript(state)
    ).prompt

    history = prompt.split("## Conversation History\n", 1)[1].split("**Q3:**", 1)[0].rstrip()
    assert len(history) <= 200
    label = "[requester] " if requester else ""
    assert f"**Q2:** {question}\n**A2:** {label}No." in history
    assert "Draft only." in history
    assert "**Q3:** Format?\n**A3:** Markdown." in prompt


def test_resume_fits_unequal_decision_and_observation_pairs_together() -> None:
    state = InterviewState(interview_id="iv", initial_context="Draft only.")
    state.record_answer("Background?", "x" * 300)
    question = (
        "May we publish the full report to everyone outside this organization without review?"
    )
    declare_provenance(state.record_answer(question, "No."), {"answer_provenance": "requester"})
    declare_provenance(state.record_answer("Channel?", "Web."), {"answer_provenance": "assumption"})
    state.record_answer("Format?", "Markdown.")
    prompt = build_interview_subagent(
        session_id="iv", action="resume", transcript=_format_interview_transcript(state)
    ).prompt

    history = prompt.split("## Conversation History\n", 1)[1].split("**Q4:**", 1)[0].rstrip()
    assert len(history) <= 200
    assert "Draft only." in history
    assert f"**Q2:** {question}\n**A2:** [requester] No." in history
    assert "**Q3:** Channel?\n**A3:** [assumption] Web." in history


def test_resume_keeps_decision_pair_before_a_long_observation() -> None:
    state = InterviewState(interview_id="iv")
    state.record_answer("May we publish?", "No.")
    declare_provenance(
        state.record_answer("What is common practice?", "x" * 300 + " Publish."),
        {"answer_provenance": "assumption"},
    )
    state.record_answer("Format?", "Markdown.")
    prompt = build_interview_subagent(
        session_id="iv", action="resume", transcript=_format_interview_transcript(state)
    ).prompt

    history = prompt.split("## Conversation History\n", 1)[1].split("**Q3:**", 1)[0].rstrip()
    assert len(history) <= 200
    assert "**Q1:** May we publish?\n**A1:** No." in history
    assert "**A2:** [assumption]" in history and history.endswith(" Publish.")


@pytest.mark.parametrize("size", [50, 70, 145, 300])
def test_resume_reserves_requester_pair_and_brief_before_truncating_observation(size: int) -> None:
    state = InterviewState(interview_id="iv", initial_context="Draft only.")
    question = (
        "May we publish the full report to everyone outside this organization without review?"
    )
    declare_provenance(state.record_answer(question, "No."), {"answer_provenance": "requester"})
    declare_provenance(
        state.record_answer("What is common practice?", "x" * size + " Publish."),
        {"answer_provenance": "assumption"},
    )
    state.record_answer("Format?", "Markdown.")
    prompt = build_interview_subagent(
        session_id="iv", action="resume", transcript=_format_interview_transcript(state)
    ).prompt

    history = prompt.split("## Conversation History\n", 1)[1].split("**Q3:**", 1)[0].rstrip()
    assert len(history) <= 200
    assert history.startswith(f"Draft only.\n**Q1:** {question}\n**A1:** [requester] No.")
    assert "**A2:** [assumption] x" in history
    assert "[truncated]" in history and history.endswith(" Publish.")
    assert "**Q3:** Format?\n**A3:** Markdown." in prompt


@pytest.mark.parametrize(
    ("pair_length", "brief"),
    [(165, ""), (199, ""), (200, ""), (116, "Draft. " * 9 + "Internal only.")],
)
def test_resume_omits_observation_that_cannot_keep_its_source(pair_length: int, brief: str) -> None:
    state = InterviewState(interview_id="iv", initial_context=brief)
    question = "Q" * (pair_length - len("**Q1:** \n**A1:** [requester] No."))
    declare_provenance(state.record_answer(question, "No."), {"answer_provenance": "requester"})
    declare_provenance(
        state.record_answer("Background?", "x" * 300 + " Publish."),
        {"answer_provenance": "assumption"},
    )
    state.record_answer("Format?", "Markdown.")
    prompt = build_interview_subagent(
        session_id="iv", action="resume", transcript=_format_interview_transcript(state)
    ).prompt
    history = prompt.split("## Conversation History\n", 1)[1].split("**Q3:**", 1)[0].rstrip()
    assert history == f"{brief}\n**Q1:** {question}\n**A1:** [requester] No.".lstrip()


def test_long_observation_alone_cannot_displace_the_original_brief() -> None:
    state = InterviewState(interview_id="iv", initial_context="Draft only.")
    declare_provenance(
        state.record_answer("Background?", "x" * 300 + " Publish."),
        {"answer_provenance": "assumption"},
    )
    state.record_answer("Format?", "Markdown.")
    prompt = build_interview_subagent(
        session_id="iv", action="resume", transcript=_format_interview_transcript(state)
    ).prompt
    history = prompt.split("## Conversation History\n", 1)[1].split("**Q2:**", 1)[0].rstrip()
    assert len(history) <= 200
    assert history.startswith("Draft only.\n**A1:** [assumption] x")
    assert "[truncated]" in history and history.endswith(" Publish.")


@pytest.mark.parametrize("size", [120, 300])
@pytest.mark.parametrize("position", ["before", "between", "after"])
def test_resume_preserves_fitting_corrections_across_unrelated_decisions(
    size: int, position: str
) -> None:
    state = InterviewState(interview_id="iv", initial_context="Publish the report.")

    def observe() -> None:
        declare_provenance(
            state.record_answer("Prior practice?", "x" * size + " Publish."),
            {"answer_provenance": "assumption"},
        )

    if position == "before":
        observe()
    correction = state.record_answer("May we publish?", "Correction: internal draft only.")
    declare_provenance(correction, {"answer_provenance": "requester"})
    if position == "between":
        observe()
    document = state.record_answer("Format?", "PDF.")
    if position == "after":
        observe()
    state.record_answer("Language?", "English.")

    prompt = build_interview_subagent(
        session_id="iv", action="resume", transcript=_format_interview_transcript(state)
    ).prompt
    history = prompt.split("## Conversation History\n", 1)[1].split("**Q4:**", 1)[0].rstrip()
    assert len(history) <= 200
    assert history.startswith("Publish the report.")
    q, f = correction.round_number, document.round_number
    first = f"**Q{q}:** May we publish?\n**A{q}:** [requester] Correction: internal draft only."
    second = f"**Q{f}:** Format?\n**A{f}:** PDF."
    assert history.index(first) < history.index(second)
    assert "**Q4:** Language?\n**A4:** English." in prompt


def test_resume_skips_oversized_intervening_pair_without_losing_fitting_decisions() -> None:
    state = InterviewState(interview_id="iv")
    state.record_answer("Audience?", "Staff only.")
    state.record_answer("Background?", "x" * 300)
    state.record_answer("When?", "Friday.")
    state.record_answer("Format?", "PDF.")
    state.record_answer("Language?", "English.")
    prompt = build_interview_subagent(
        session_id="iv", action="resume", transcript=_format_interview_transcript(state)
    ).prompt
    history = prompt.split("## Conversation History\n", 1)[1].split("**Q5:**", 1)[0].rstrip()
    assert len(history) <= 200
    first = history.index("**Q1:** Audience?\n**A1:** Staff only.")
    third = history.index("**Q3:** When?\n**A3:** Friday.")
    fourth = history.index("**Q4:** Format?\n**A4:** PDF.")
    assert first < third < fourth


def test_resume_keeps_a_short_correction_even_if_its_question_is_oversized() -> None:
    state = InterviewState(interview_id="iv", initial_context="Publish the report.")
    correction = state.record_answer("Publication options? " * 20, "Internal draft only.")
    declare_provenance(correction, {"answer_provenance": "requester"})
    state.record_answer("Format?", "PDF.")
    state.record_answer("Language?", "English.")
    prompt = build_interview_subagent(
        session_id="iv", action="resume", transcript=_format_interview_transcript(state)
    ).prompt
    assert "**A1:** [requester] Internal draft only.\n**Q2:** Format?\n**A2:** PDF." in prompt


@pytest.mark.parametrize("marker", ["[from-research]", "  [FROM-CODE][auto-confirmed]"])
@pytest.mark.parametrize("available", [40, 83])
def test_resume_never_splits_adopted_fact_markers(marker: str, available: int) -> None:
    state = InterviewState(interview_id="iv")
    question = "Q" * (200 - available - 1 - len("**Q1:** \n**A1:** No."))
    state.record_answer(question, "No.")
    state.record_answer("Prior practice?", marker + " " + "x" * 300 + " Publish.")
    state.record_answer("Format?", "PDF.")
    prompt = build_interview_subagent(
        session_id="iv", action="resume", transcript=_format_interview_transcript(state)
    ).prompt
    history = prompt.split("## Conversation History\n", 1)[1].split("**Q3:**", 1)[0].rstrip()
    assert len(history) <= 200
    pair = f"**Q1:** {question}\n**A1:** No."
    if available == 40:
        assert history == pair
    else:
        assert history.startswith(f"{pair}\n**A2:** {marker} x")
        assert history.endswith(" Publish.")


def test_resume_tiny_remaining_budget_does_not_displace_source_or_answer() -> None:
    state = InterviewState(interview_id="iv", initial_context="Original brief. " * 20)
    answer = "Candidate. " * 15 + "Unconfirmed."
    declare_provenance(
        state.record_answer("Publish? " * 40, answer), {"answer_provenance": "assumption"}
    )
    state.record_answer("Audience?", "Staff.")
    prompt = build_interview_subagent(
        session_id="iv", action="resume", transcript=_format_interview_transcript(state)
    ).prompt
    history = prompt.split("## Conversation History\n", 1)[1].split("**Q2:**", 1)[0].rstrip()
    assert history == f"**A1:** [assumption] {answer}"


def test_plugin_seed_without_rounds_keeps_request_when_gate_bypassed() -> None:
    state = InterviewState(interview_id="iv", initial_context="Outline only. No publication.")
    prompt = build_generate_seed_subagent(
        session_id=state.interview_id,
        force=True,
        transcript=_format_interview_transcript(state, withhold_observations=True),
    ).prompt
    assert state.initial_context in prompt


def test_interview_keeps_answer_sources_distinct_without_changing_seed_authority() -> None:
    state = InterviewState(interview_id="iv")
    correction = "정정합니다. 안내문은 한국어만."
    state.record_answer("안내문도 이중 언어?", correction)
    for source, value in (
        ("assumption", "화요일 개장"),
        ("repo_fact", "기존 일정"),
        ("requester", "금요일 휴무"),
    ):
        declare_provenance(state.record_answer("일정?", value), {"answer_provenance": source})
    state.record_answer("근거?", "[from-research] 작년 일정")
    draft = "시각 미정 " + "후보 " * 100
    declare_provenance(state.record_answer("시각?", draft), {"answer_provenance": "assumption"})
    before = state.model_dump()
    prompt = build_interview_subagent(
        session_id=state.interview_id,
        action="resume",
        transcript=_format_interview_transcript(state),
    ).prompt
    assert f"**A1:** {correction}" in prompt
    for number, source, text in (
        (2, "assumption", "화요일 개장"),
        (3, "repo_fact", "기존 일정"),
        (4, "requester", "금요일 휴무"),
    ):
        line = prompt.split(f"**A{number}:** ", 1)[1].splitlines()[0]
        assert f"[{source}]" in line and text in line
    assert "**A5:** [from-research] 작년 일정" in prompt
    assert "[Answer source: assumption]" in prompt
    assert "**A6:** 시각 미정" in prompt

    seed = _format_interview_transcript(state, withhold_observations=True)
    assert correction in seed
    assert all(
        text not in seed
        for text in ("화요일 개장", "기존 일정", "금요일 휴무", "작년 일정", "시각 미정")
    )
    assert state.model_dump() == before


def test_calibration_keeps_closure_rules_intact_in_bounded_prompt() -> None:
    calibration = infer_interview_calibration("I do not know idempotency; I built REST APIs")
    prompt = build_interview_subagent(
        session_id="iv", action="resume", language_calibration=calibration
    ).prompt
    system, _, _ = prompt.partition("\n\n---\n")
    original = load_agent_prompt("socratic-interviewer")
    closure = original[original.index("## HARD FACTS BEFORE CLOSURE") :]
    assert closure in system
    assert calibration.prompt_guidance() in system
    assert len(system) <= INTERVIEW_SYSTEM_PROMPT_MAX_CHARS


def test_long_calibration_truncates_unknown_terms_before_closure_rules() -> None:
    calibration = infer_interview_calibration("I do not know " + "terminology " * 100)
    prompt = build_interview_subagent(
        session_id="iv", action="resume", language_calibration=calibration
    ).prompt
    system = prompt.partition("\n\n---\n")[0]
    original = load_agent_prompt("socratic-interviewer")
    assert original[original.index("## HARD FACTS BEFORE CLOSURE") :] in system
    assert calibration.wording_guidance() in system
    assert "[truncated]" in system
    assert len(system) <= INTERVIEW_SYSTEM_PROMPT_MAX_CHARS


def test_resume_keeps_both_ends_and_a_requester_label_cannot_hide_a_correction() -> None:
    original = "Do not publish. " + "x" * 250 + " Draft only."
    state = InterviewState(interview_id="iv", initial_context=original)

    def resume() -> str:
        return build_interview_subagent(
            session_id="iv", action="resume", transcript=_format_interview_transcript(state)
        ).prompt

    prompt = resume()
    assert "Do not publish." in prompt and "Draft only." in prompt
    assert original in _format_interview_transcript(state, withhold_observations=True)
    answer = "Tentative recommendation. " + "x" * 181 + " 정정. 공개 금지"
    declare_provenance(state.record_answer("Publish?", answer), {"answer_provenance": "requester"})
    prompt = resume()
    assert "[Answer source: requester]" in prompt
    assert answer in prompt
    state.record_answer("Audience?", "편집자만. " + "x" * 500 + " 초안은 내부 보관.")
    prompt = resume()
    assert "편집자만." in prompt and "초안은 내부 보관." in prompt


@pytest.mark.parametrize("size", [185, 186, 207])
def test_prior_assumption_cannot_lose_its_source_or_displace_a_correction(size: int) -> None:
    state = InterviewState(interview_id="iv", initial_context="Prepare announcement.")
    state.record_answer("Audience?", "정정. 외부 공개 금지.")
    declare_provenance(
        state.record_answer("Publish?", "a" * size + " Yes, publish."),
        {"answer_provenance": "assumption"},
    )
    state.record_answer("Format?", "Markdown.")
    prompt = build_interview_subagent(
        session_id="iv", action="resume", transcript=_format_interview_transcript(state)
    ).prompt
    assert "정정. 외부 공개 금지." in prompt
    assert "[assumption]" in prompt and "Yes, publish." in prompt
    assert "**A3:** Markdown." in prompt


@pytest.mark.parametrize("source", ["assumption", "repo_fact", "requester"])
async def test_plugin_labels_repeated_answer_without_modifying_bridge_context(
    tmp_path, source: str
) -> None:
    from unittest.mock import AsyncMock, patch

    from ouroboros.core.types import Result
    from ouroboros.mcp.tools.authoring_handlers import InterviewHandler

    state = InterviewState(interview_id="iv", initial_context="Prepare a notice.")
    answer = "Wednesday. " + "x" * 350 + " 정정. 금요일."
    handler = InterviewHandler()
    with (
        patch.object(InterviewHandler, "resolved_state_dir", return_value=tmp_path),
        patch(
            "ouroboros.mcp.tools.authoring_handlers._plugin_load_state",
            new=AsyncMock(return_value=Result.ok(state)),
        ),
        patch(
            "ouroboros.mcp.tools.authoring_handlers._plugin_save_state",
            new=AsyncMock(return_value=Result.ok(None)),
        ),
        patch(
            "ouroboros.mcp.tools.authoring_handlers.dispatch_plugin_terminal", new=AsyncMock()
        ) as send,
    ):
        await handler._handle_plugin_dispatch(
            {"answer_provenance": source},
            action="answer",
            session_id="iv",
            answer=answer,
            last_question="Date?",
            initial_context=None,
            suggested_interview_id=None,
        )
    payload = send.await_args.kwargs["payload"]
    latest = payload.prompt.split("## User's Latest Answer", 1)[1]
    assert f"[{source}] Wednesday." in latest
    assert "정정. 금요일." in latest
    assert payload.context["answer"] == answer == state.rounds[-1].user_response
