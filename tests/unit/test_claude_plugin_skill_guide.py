"""Tests for Claude plugin skill execution guide artifact."""

from pathlib import Path

import pytest

from ouroboros.backends.capabilities import (
    _BY_NAME,
    render_backend_skill_capability_guide,
)

BACKENDS = sorted(
    {capability.name for capability in _BY_NAME.values() if capability.skill_execution_capabilities}
)


def test_claude_plugin_ships_rendered_skill_capability_guide() -> None:
    guide_path = Path(".claude-plugin") / "SKILL_CAPABILITY_GUIDE.md"

    # The Claude plugin artifact is generated from the backend capability registry;
    # update it by rendering this helper rather than hand-editing the snapshot.
    assert guide_path.read_text(encoding="utf-8") == render_backend_skill_capability_guide("claude")


def test_claude_plugin_interview_skill_includes_lateral_review_dispatch() -> None:
    skill_path = Path("skills") / "interview" / "SKILL.md"
    skill_text = skill_path.read_text(encoding="utf-8")

    assert "question_advisory_subagents` is present you MUST process every" in skill_text
    assert 'dispatch_mode="host_decides"' in skill_text
    # Parallel fan-out is named by capability; each runtime's guide maps it.
    assert "one child per payload through the active runtime's `orchestrate_subagents`" in (
        skill_text
    )
    assert "single fan-out turn" in skill_text
    assert "Task/Agent" not in skill_text
    assert "native subagent" not in skill_text
    assert "Task/Agent" in render_backend_skill_capability_guide("claude")
    assert "one Codex subagent per payload" in render_backend_skill_capability_guide("codex")
    assert "dispatch_subagents_if_supported" in skill_text
    assert "process_payloads_sequentially" in skill_text
    assert "host action selects the execution strategy" in skill_text
    assert "Never reconstruct" in skill_text and "prompts from prose" in skill_text
    assert "`run_lateral_review`" in skill_text
    assert "**Milestone lateral-review dispatch**" in skill_text
    assert "meta.lateral_review_tool_args" in skill_text
    assert "required lightweight subagent review" in skill_text


def test_interview_skill_asks_without_subagents_by_default() -> None:
    skill_text = (Path("skills") / "interview" / "SKILL.md").read_text(encoding="utf-8")

    assert "**Answer help (every question, no subagents)**" in skill_text
    assert "`question_advisory: true`" in skill_text


@pytest.mark.parametrize("backend", BACKENDS)
def test_no_backend_guide_orders_a_review_for_an_ordinary_question(backend: str) -> None:
    guide = render_backend_skill_capability_guide(backend)

    assert "do not start a review for an ordinary interview question" in guide
    assert "researcher, contrarian, and" not in guide


def test_claude_plugin_unstuck_skill_includes_host_capability_contract() -> None:
    skill_path = Path("skills") / "unstuck" / "SKILL.md"
    skill_text = skill_path.read_text(encoding="utf-8")

    assert (
        '{"dispatch_mode": "host_decides", "host_action": "dispatch_subagents_if_supported"'
    ) in skill_text
    assert '"execution_preference": "parallel"' in skill_text
    assert '"fallback_strategy": "sequential"' in skill_text
    assert "capability-neutral `host_decides`" in skill_text
    assert "##### Debate, constrained runtime without sub-agent dispatch" in skill_text
    assert 'dispatch_mode="sequential"' in skill_text
    assert 'dispatch_mode="host_decides"' in skill_text
    assert "result_correlation_key" in skill_text
    assert 'legacy_dispatch_mode="inline_fallback"' in skill_text
    assert 'Debate response (`dispatch_mode = "inline_fallback"`)' not in skill_text


def test_interview_skill_runs_the_seed_ready_guard_in_the_main_session() -> None:
    skill_text = (Path("skills") / "interview" / "SKILL.md").read_text(encoding="utf-8")
    step8 = skill_text.split("8. **Seed-ready Acceptance Guard.**", 1)[1].split(
        "9. **Restate gate**", 1
    )[0]

    assert "in one pass and without subagents" in step8
    assert "`orchestrate_subagents`" not in step8
    for check in ("Closure:", "Assumptions:", "Gaps:", "Ambition:"):
        assert check in step8
    assert "blocks closure" in step8
    assert "Settle every smaller point yourself" in step8
    assert "List the defaults from step 8" in skill_text


def test_interview_and_seed_skills_do_not_stop_the_user_for_their_own_checks() -> None:
    interview = (Path("skills") / "interview" / "SKILL.md").read_text(encoding="utf-8")
    seed = (Path("skills") / "seed" / "SKILL.md").read_text(encoding="utf-8")

    assert "Do not ask the user to confirm your summary" in interview
    assert "Send as-is" not in interview
    assert "Restate gate and explicit user approval" in interview
    assert "Do not run QA on your own" in seed
