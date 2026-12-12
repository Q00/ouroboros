"""Tests for the Level Coordinator module.

Tests cover:
- FileConflict and CoordinatorReview data models
- detect_file_conflicts() with various scenarios
- _collect_file_modifications() for atomic and decomposed results
- _build_review_prompt() formatting
- _parse_review_response() JSON parsing and fallback
- build_context_prompt() integration with coordinator_review
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import UTC, datetime

import pytest

from ouroboros.orchestrator.adapter import (
    AgentMessage,
    ParamSupport,
    RuntimeCapabilities,
    RuntimeHandle,
)
from ouroboros.orchestrator.coordinator import (
    CoordinatorReview,
    FileConflict,
    LevelCoordinator,
    _build_review_prompt,
    _collect_file_modifications,
    _parse_review_response,
    build_coordinator_started_payload,
    derive_coordinator_tools,
    validate_coordinator_started_payload,
)
from ouroboros.orchestrator.level_context import (
    ACContextSummary,
    LevelContext,
    build_context_prompt,
)
from ouroboros.orchestrator.parallel_executor import ACExecutionResult
from ouroboros.orchestrator.recoverable_failure import UsageLimitPauseConsequence

# =============================================================================
# Data Model Tests
# =============================================================================


class TestFileConflict:
    """Tests for FileConflict dataclass."""

    def test_basic_creation(self):
        conflict = FileConflict(
            file_path="src/app.py",
            ac_indices=(0, 2),
        )
        assert conflict.file_path == "src/app.py"
        assert conflict.ac_indices == (0, 2)
        assert conflict.resolved is False
        assert conflict.resolution_description == ""

    def test_resolved_conflict(self):
        conflict = FileConflict(
            file_path="src/app.py",
            ac_indices=(0, 1),
            resolved=True,
            resolution_description="Merged imports from both ACs",
        )
        assert conflict.resolved is True
        assert conflict.resolution_description == "Merged imports from both ACs"

    def test_frozen(self):
        conflict = FileConflict(file_path="a.py", ac_indices=(0,))
        with pytest.raises(AttributeError):
            conflict.file_path = "b.py"


class TestCoordinatorReview:
    """Tests for CoordinatorReview dataclass."""

    def test_basic_creation(self):
        review = CoordinatorReview(level_number=1)
        assert review.level_number == 1
        assert review.conflicts_detected == ()
        assert review.review_summary == ""
        assert review.fixes_applied == ()
        assert review.warnings_for_next_level == ()
        assert review.duration_seconds == 0.0
        assert review.session_id is None
        assert review.session_scope_id is None
        assert review.session_state_path is None
        assert review.scope == "level"
        assert review.session_role == "coordinator"
        assert review.stage_index == 0
        assert review.artifact_scope == "level"
        assert review.artifact_owner == "coordinator"
        assert review.artifact_type == "coordinator_review"
        assert review.artifact_owner_id == "level_1_coordinator_reconciliation"
        assert (
            review.artifact_state_path
            == "execution.levels.level_1.coordinator_reconciliation_session"
        )

    def test_full_review(self):
        conflict = FileConflict(
            file_path="src/routes.py",
            ac_indices=(0, 1),
            resolved=True,
        )
        review = CoordinatorReview(
            level_number=2,
            conflicts_detected=(conflict,),
            review_summary="Resolved import conflict in routes.py",
            fixes_applied=("Merged duplicate import statements",),
            warnings_for_next_level=("Ensure routes are registered in main.py",),
            duration_seconds=5.3,
            session_id="sess_abc",
            session_scope_id="exec_scope_level_2_coordinator_reconciliation",
            session_state_path=(
                "execution.workflows.exec_scope.levels.level_2.coordinator_reconciliation_session"
            ),
        )
        assert len(review.conflicts_detected) == 1
        assert review.conflicts_detected[0].resolved is True
        assert len(review.fixes_applied) == 1
        assert len(review.warnings_for_next_level) == 1
        assert review.session_scope_id == "exec_scope_level_2_coordinator_reconciliation"
        assert (
            review.session_state_path == "execution.workflows.exec_scope.levels.level_2."
            "coordinator_reconciliation_session"
        )
        assert review.artifact_owner_id == "exec_scope_level_2_coordinator_reconciliation"
        assert (
            review.artifact_state_path == "execution.workflows.exec_scope.levels.level_2."
            "coordinator_reconciliation_session"
        )

    def test_artifact_payload_is_explicitly_level_scoped(self):
        review = CoordinatorReview(
            level_number=3,
            session_scope_id="level_3_coordinator_reconciliation",
            session_state_path="execution.levels.level_3.coordinator_reconciliation_session",
            final_output='{"review_summary":"resolved"}',
        )

        assert review.to_artifact_payload() == {
            "scope": "level",
            "session_role": "coordinator",
            "stage_index": 2,
            "level_number": 3,
            "session_scope_id": "level_3_coordinator_reconciliation",
            "session_state_path": "execution.levels.level_3.coordinator_reconciliation_session",
            "artifact_scope": "level",
            "artifact_owner": "coordinator",
            "artifact_owner_id": "level_3_coordinator_reconciliation",
            "artifact": '{"review_summary":"resolved"}',
            "artifact_type": "coordinator_review",
        }

    @staticmethod
    def _completed_payload() -> tuple[dict[str, object], FileConflict]:
        conflict = FileConflict(file_path="src/shared.py", ac_indices=(0, 1))
        review = CoordinatorReview(
            level_number=1,
            conflicts_detected=(conflict,),
            review_summary="Reconciled shared.py",
            fixes_applied=("Merged edits",),
            warnings_for_next_level=("Verify integration",),
            duration_seconds=1.0,
            session_id="coordinator-native-session",
            session_scope_id="exec:l0:coord",
            session_state_path="execution/exec/level-0/coordinator.json",
            final_output="coordinator final output",
            recoverable_quota_pause=UsageLimitPauseConsequence(
                reason="Usage limit reached. Please try again in 5 hours.",
                resume_hint=(
                    "Provider usage/quota window reached. Resume after "
                    "2026-01-01T05:00:00+00:00 (wait at least 5 hours)."
                ),
                pause_seconds=18_000,
                resume_after=datetime(2026, 1, 1, 5, tzinfo=UTC),
            ),
        )
        return (
            review.to_completed_event_payload(
                execution_id="exec",
                session_id="session",
            ),
            conflict,
        )

    def test_completed_artifact_producer_and_parser_share_one_closed_schema(self) -> None:
        payload, conflict = self._completed_payload()

        restored = CoordinatorReview.from_artifact_payload(
            payload,
            level_number=1,
            expected_conflicts=(conflict,),
            execution_id="exec",
            session_id="session",
            session_scope_id="exec:l0:coord",
            session_state_path="execution/exec/level-0/coordinator.json",
        )

        assert restored.review_summary == "Reconciled shared.py"
        assert restored.conflicts_detected == (conflict,)
        assert restored.recoverable_quota_pause == UsageLimitPauseConsequence(
            reason="Usage limit reached. Please try again in 5 hours.",
            resume_hint=(
                "Provider usage/quota window reached. Resume after "
                "2026-01-01T05:00:00+00:00 (wait at least 5 hours)."
            ),
            pause_seconds=18_000,
            resume_after=datetime(2026, 1, 1, 5, tzinfo=UTC),
        )

    @pytest.mark.parametrize("invalid", (0, 1, "true", {}, {"schema_version": 1}))
    def test_completed_artifact_rejects_invalid_quota_pause_consequence(
        self,
        invalid: object,
    ) -> None:
        payload, conflict = self._completed_payload()
        payload["recoverable_quota_pause"] = invalid

        with pytest.raises(ValueError, match="recoverable quota consequence"):
            CoordinatorReview.from_artifact_payload(
                payload,
                level_number=1,
                expected_conflicts=(conflict,),
                execution_id="exec",
                session_id="session",
                session_scope_id="exec:l0:coord",
                session_state_path="execution/exec/level-0/coordinator.json",
            )

    def test_completed_artifact_rejects_legacy_schema_without_quota_state(self) -> None:
        payload, conflict = self._completed_payload()
        payload["schema_version"] = 1
        del payload["recoverable_quota_pause"]

        with pytest.raises(ValueError, match="schema v3"):
            CoordinatorReview.from_artifact_payload(
                payload,
                level_number=1,
                expected_conflicts=(conflict,),
                execution_id="exec",
                session_id="session",
                session_scope_id="exec:l0:coord",
                session_state_path="execution/exec/level-0/coordinator.json",
            )

    @pytest.mark.parametrize(
        ("field", "oversized"),
        (
            ("artifact", "x" * 256_001),
            ("review_summary", "x" * 64_001),
            ("coordinator_session_id", "x" * 1_025),
            ("fixes_applied", ["x"] * 1_025),
            ("warnings_for_next_level", ["x"] * 1_025),
            ("fixes_applied", ["x" * 8_193]),
        ),
    )
    def test_completed_artifact_text_and_list_populations_are_bounded(
        self,
        field: str,
        oversized: object,
    ) -> None:
        payload, conflict = self._completed_payload()
        payload[field] = oversized

        with pytest.raises(ValueError):
            CoordinatorReview.from_artifact_payload(
                payload,
                level_number=1,
                expected_conflicts=(conflict,),
                execution_id="exec",
                session_id="session",
                session_scope_id="exec:l0:coord",
                session_state_path="execution/exec/level-0/coordinator.json",
            )

    def test_completed_artifact_conflict_rows_and_indices_are_bounded(self) -> None:
        payload, conflict = self._completed_payload()
        conflict_row = payload["conflicts_detected"][0]
        payloads = []

        too_many_rows = dict(payload)
        too_many_rows["conflicts_detected"] = [conflict_row] * 4_097
        payloads.append(too_many_rows)

        too_many_indices = dict(payload)
        too_many_indices["conflicts_detected"] = [
            {
                **conflict_row,
                "ac_indices": list(range(4_097)),
            }
        ]
        payloads.append(too_many_indices)

        for candidate in payloads:
            with pytest.raises(ValueError):
                CoordinatorReview.from_artifact_payload(
                    candidate,
                    level_number=1,
                    expected_conflicts=(conflict,),
                    execution_id="exec",
                    session_id="session",
                    session_scope_id="exec:l0:coord",
                    session_state_path="execution/exec/level-0/coordinator.json",
                )

    def test_completed_artifact_key_inspection_is_finite(self) -> None:
        payload, conflict = self._completed_payload()

        class EndlessMapping(Mapping[str, object]):
            def __init__(self) -> None:
                self.iterations = 0

            def __getitem__(self, key: str) -> object:
                return payload[key]

            def __iter__(self) -> Iterator[str]:
                for key in payload:
                    self.iterations += 1
                    yield key
                while True:
                    self.iterations += 1
                    yield "extra"

            def __len__(self) -> int:
                return len(payload) + 1

        endless = EndlessMapping()
        with pytest.raises(ValueError):
            CoordinatorReview.from_artifact_payload(
                endless,
                level_number=1,
                expected_conflicts=(conflict,),
                execution_id="exec",
                session_id="session",
                session_scope_id="exec:l0:coord",
                session_state_path="execution/exec/level-0/coordinator.json",
            )
        assert endless.iterations == len(payload) + 1

    def test_completed_conflict_key_inspection_is_finite(self) -> None:
        payload, conflict = self._completed_payload()
        raw_conflict = payload["conflicts_detected"][0]

        class EndlessConflictMapping(Mapping[str, object]):
            def __init__(self) -> None:
                self.iterations = 0

            def __getitem__(self, key: str) -> object:
                return raw_conflict[key]

            def __iter__(self) -> Iterator[str]:
                for key in raw_conflict:
                    self.iterations += 1
                    yield key
                while True:
                    self.iterations += 1
                    yield "extra"

            def __len__(self) -> int:
                return len(raw_conflict) + 1

        endless = EndlessConflictMapping()
        payload["conflicts_detected"] = [endless]
        with pytest.raises(ValueError):
            CoordinatorReview.from_artifact_payload(
                payload,
                level_number=1,
                expected_conflicts=(conflict,),
                execution_id="exec",
                session_id="session",
                session_scope_id="exec:l0:coord",
                session_state_path="execution/exec/level-0/coordinator.json",
            )
        assert endless.iterations == len(raw_conflict) + 1

    def test_started_artifact_uses_the_same_bounded_conflict_population(self) -> None:
        conflict = FileConflict(file_path="src/shared.py", ac_indices=(0, 1))
        payload = build_coordinator_started_payload(
            execution_id="exec",
            session_id="session",
            level_number=1,
            session_scope_id="exec:l0:coord",
            session_state_path="execution/exec/level-0/coordinator.json",
            conflicts=[conflict],
        )

        validate_coordinator_started_payload(
            payload,
            execution_id="exec",
            session_id="session",
            level_number=1,
            session_scope_id="exec:l0:coord",
            session_state_path="execution/exec/level-0/coordinator.json",
            expected_conflicts=(conflict,),
        )
        payload["conflicts"] = [{"file_path": "src/shared.py", "ac_indices": list(range(4_097))}]
        with pytest.raises(ValueError):
            validate_coordinator_started_payload(
                payload,
                execution_id="exec",
                session_id="session",
                level_number=1,
                session_scope_id="exec:l0:coord",
                session_state_path="execution/exec/level-0/coordinator.json",
                expected_conflicts=(conflict,),
            )

    def test_4097_production_conflicts_round_trip_with_population_derived_bounds(self) -> None:
        """Accepted result paths define the exact durable parser population."""

        paths = (
            "src/" + "p" * 4_097,
            *(f"src/generated_{index}.py" for index in range(4_096)),
        )
        results = [
            ACExecutionResult(
                ac_index=ac_index,
                ac_content=f"AC {ac_index}",
                success=True,
                conflict_files=paths,
            )
            for ac_index in (0, 1)
        ]
        conflicts = LevelCoordinator.detect_file_conflicts(results)
        assert len(conflicts) == len(paths)

        started = build_coordinator_started_payload(
            execution_id="exec",
            session_id="session",
            level_number=1,
            session_scope_id="exec:l0:coord",
            session_state_path="execution/exec/level-0/coordinator.json",
            conflicts=conflicts,
        )
        validate_coordinator_started_payload(
            started,
            execution_id="exec",
            session_id="session",
            level_number=1,
            session_scope_id="exec:l0:coord",
            session_state_path="execution/exec/level-0/coordinator.json",
            expected_conflicts=tuple(conflicts),
        )

        completed = CoordinatorReview(
            level_number=1,
            conflicts_detected=tuple(conflicts),
            review_summary="Population reviewed",
            duration_seconds=1.0,
            session_scope_id="exec:l0:coord",
            session_state_path="execution/exec/level-0/coordinator.json",
            final_output="coordinator final output",
        ).to_completed_event_payload(execution_id="exec", session_id="session")
        restored = CoordinatorReview.from_artifact_payload(
            completed,
            level_number=1,
            expected_conflicts=tuple(conflicts),
            execution_id="exec",
            session_id="session",
            session_scope_id="exec:l0:coord",
            session_state_path="execution/exec/level-0/coordinator.json",
        )

        assert len(started["conflicts"]) == len(paths)
        assert restored.conflicts_detected == tuple(conflicts)

    def test_4097_writer_population_round_trips_one_shared_conflict(self) -> None:
        """Per-conflict writer indices use the admitted result population as their bound."""

        results = [
            ACExecutionResult(
                ac_index=ac_index,
                ac_content=f"AC {ac_index}",
                success=True,
                conflict_files=("src/shared.py",),
            )
            for ac_index in range(4_097)
        ]
        conflicts = LevelCoordinator.detect_file_conflicts(results)
        assert conflicts == [
            FileConflict(file_path="src/shared.py", ac_indices=tuple(range(4_097)))
        ]

        started = build_coordinator_started_payload(
            execution_id="exec",
            session_id="session",
            level_number=1,
            session_scope_id="exec:l0:coord",
            session_state_path="execution/exec/level-0/coordinator.json",
            conflicts=conflicts,
        )
        validate_coordinator_started_payload(
            started,
            execution_id="exec",
            session_id="session",
            level_number=1,
            session_scope_id="exec:l0:coord",
            session_state_path="execution/exec/level-0/coordinator.json",
            expected_conflicts=tuple(conflicts),
        )

        completed = CoordinatorReview(
            level_number=1,
            conflicts_detected=tuple(conflicts),
            review_summary="Writer population reviewed",
            duration_seconds=1.0,
            session_scope_id="exec:l0:coord",
            session_state_path="execution/exec/level-0/coordinator.json",
            final_output="coordinator final output",
        ).to_completed_event_payload(execution_id="exec", session_id="session")
        restored = CoordinatorReview.from_artifact_payload(
            completed,
            level_number=1,
            expected_conflicts=tuple(conflicts),
            execution_id="exec",
            session_id="session",
            session_scope_id="exec:l0:coord",
            session_state_path="execution/exec/level-0/coordinator.json",
        )

        assert restored.conflicts_detected == tuple(conflicts)

    def test_conflict_paths_keep_a_finite_per_item_bound(self) -> None:
        """Population-derived counts do not make each durable item unbounded."""

        conflict = FileConflict(file_path="p" * 32_769, ac_indices=(0, 1))
        with pytest.raises(ValueError, match="durable bounds"):
            build_coordinator_started_payload(
                execution_id="exec",
                session_id="session",
                level_number=1,
                session_scope_id="exec:l0:coord",
                session_state_path="execution/exec/level-0/coordinator.json",
                conflicts=[conflict],
            )

    def test_frozen(self):
        review = CoordinatorReview(level_number=1)
        with pytest.raises(AttributeError):
            review.level_number = 2


# =============================================================================
# detect_file_conflicts Tests
# =============================================================================


def _make_result(
    ac_index: int,
    tool_calls: list[tuple[str, str]] | None = None,
    sub_results: list[ACExecutionResult] | None = None,
) -> ACExecutionResult:
    """Helper to create ACExecutionResult with specific tool calls.

    Args:
        ac_index: AC index.
        tool_calls: List of (tool_name, file_path) tuples.
        sub_results: Optional sub-results for decomposed ACs.
    """
    messages = []
    for tool_name, file_path in tool_calls or []:
        messages.append(
            AgentMessage(
                type="assistant",
                content=f"Using {tool_name}",
                tool_name=tool_name,
                data={"tool_input": {"file_path": file_path}},
            )
        )
    return ACExecutionResult(
        ac_index=ac_index,
        ac_content=f"AC {ac_index + 1} content",
        success=True,
        messages=tuple(messages),
        sub_results=tuple(sub_results or []),
    )


class _StubCoordinatorRuntime:
    """Minimal runtime stub for coordinator review tests."""

    def __init__(self, messages: tuple[AgentMessage, ...]) -> None:
        self._messages = messages
        self.calls: list[dict[str, object]] = []
        self._runtime_handle_backend = "opencode"
        self._cwd = "/tmp/project"
        self._permission_mode = "acceptEdits"
        self.capabilities = RuntimeCapabilities(
            skill_dispatch=True,
            targeted_resume=True,
            structured_output=True,
        )

    @property
    def runtime_backend(self) -> str:
        return self._runtime_handle_backend

    @property
    def working_directory(self) -> str | None:
        return self._cwd

    @property
    def permission_mode(self) -> str | None:
        return self._permission_mode

    def frugality_runtime_attestation(self) -> Mapping[str, object]:
        implementation = f"{type(self).__module__}.{type(self).__qualname__}"
        return {
            "schema_version": 1,
            "schema_id": "test.coordinator_runtime.v1",
            "implementation": implementation,
            "runtime_backend": "opencode",
            "runtime_handle_backend": "opencode",
            "settings": {"fixture": "coordinator"},
        }

    async def execute_task(
        self,
        prompt: str,
        tools: list[str] | None = None,
        system_prompt: str | None = None,
        resume_handle: RuntimeHandle | None = None,
        resume_session_id: str | None = None,
        reasoning_effort: str | None = None,
    ):
        self.calls.append(
            {
                "prompt": prompt,
                "tools": tools,
                "system_prompt": system_prompt,
                "resume_handle": resume_handle,
                "resume_session_id": resume_session_id,
                "reasoning_effort": reasoning_effort,
            }
        )
        for message in self._messages:
            yield message


class TestDetectFileConflicts:
    """Tests for LevelCoordinator.detect_file_conflicts()."""

    def test_no_results(self):
        conflicts = LevelCoordinator.detect_file_conflicts([])
        assert conflicts == []

    def test_no_conflicts_different_files(self):
        results = [
            _make_result(0, [("Write", "src/a.py")]),
            _make_result(1, [("Edit", "src/b.py")]),
        ]
        conflicts = LevelCoordinator.detect_file_conflicts(results)
        assert conflicts == []

    def test_single_conflict(self):
        results = [
            _make_result(0, [("Write", "src/app.py")]),
            _make_result(1, [("Edit", "src/app.py")]),
        ]
        conflicts = LevelCoordinator.detect_file_conflicts(results)
        assert len(conflicts) == 1
        assert conflicts[0].file_path == "src/app.py"
        assert conflicts[0].ac_indices == (0, 1)
        assert conflicts[0].resolved is False


def test_derive_coordinator_tools_matches_policy_envelope() -> None:
    assert derive_coordinator_tools("opencode") == ["Read", "Edit", "Bash", "Glob", "Grep"]

    def test_multiple_conflicts(self):
        results = [
            _make_result(0, [("Write", "src/a.py"), ("Edit", "src/b.py")]),
            _make_result(1, [("Edit", "src/a.py")]),
            _make_result(2, [("Write", "src/b.py"), ("Write", "src/c.py")]),
        ]
        conflicts = LevelCoordinator.detect_file_conflicts(results)
        assert len(conflicts) == 2
        # Sorted by file path
        assert conflicts[0].file_path == "src/a.py"
        assert conflicts[0].ac_indices == (0, 1)
        assert conflicts[1].file_path == "src/b.py"
        assert conflicts[1].ac_indices == (0, 2)

    def test_three_way_conflict(self):
        results = [
            _make_result(0, [("Write", "src/shared.py")]),
            _make_result(1, [("Edit", "src/shared.py")]),
            _make_result(2, [("Edit", "src/shared.py")]),
        ]
        conflicts = LevelCoordinator.detect_file_conflicts(results)
        assert len(conflicts) == 1
        assert conflicts[0].ac_indices == (0, 1, 2)

    def test_ignores_read_and_other_tools(self):
        results = [
            _make_result(
                0,
                [("Write", "src/app.py")],
            ),
            ACExecutionResult(
                ac_index=1,
                ac_content="AC 2",
                success=True,
                messages=(
                    AgentMessage(
                        type="assistant",
                        content="Reading",
                        tool_name="Read",
                        data={"tool_input": {"file_path": "src/app.py"}},
                    ),
                    AgentMessage(
                        type="assistant",
                        content="Grepping",
                        tool_name="Grep",
                        data={"tool_input": {"pattern": "import"}},
                    ),
                ),
            ),
        ]
        conflicts = LevelCoordinator.detect_file_conflicts(results)
        assert conflicts == []

    def test_same_ac_multiple_edits_no_conflict(self):
        """Same AC editing same file multiple times is NOT a conflict."""
        results = [
            _make_result(0, [("Write", "src/app.py"), ("Edit", "src/app.py")]),
        ]
        conflicts = LevelCoordinator.detect_file_conflicts(results)
        assert conflicts == []

    def test_decomposed_sub_acs_inherit_parent_index(self):
        """Sub-AC modifications are attributed to the parent AC index."""
        grandchild = ACExecutionResult(
            ac_index=10000,
            ac_content="Nested Sub-AC",
            success=True,
            messages=(
                AgentMessage(
                    type="assistant",
                    content="Writing",
                    tool_name="Write",
                    data={"tool_input": {"file_path": "src/shared.py"}},
                ),
            ),
        )
        sub_result = ACExecutionResult(
            ac_index=100,  # Sub-AC index (parent * 100 + sub)
            ac_content="Sub-AC 1",
            success=True,
            is_decomposed=True,
            sub_results=(grandchild,),
        )
        results = [
            _make_result(0, sub_results=[sub_result]),
            _make_result(1, [("Edit", "src/shared.py")]),
        ]
        conflicts = LevelCoordinator.detect_file_conflicts(results)
        assert len(conflicts) == 1
        assert conflicts[0].ac_indices == (0, 1)

    def test_no_file_path_in_tool_input(self):
        """Messages without file_path in tool_input are safely ignored."""
        results = [
            ACExecutionResult(
                ac_index=0,
                ac_content="AC 1",
                success=True,
                messages=(
                    AgentMessage(
                        type="assistant",
                        content="Writing",
                        tool_name="Write",
                        data={"tool_input": {}},  # No file_path
                    ),
                ),
            ),
        ]
        conflicts = LevelCoordinator.detect_file_conflicts(results)
        assert conflicts == []


# =============================================================================
# _collect_file_modifications Tests
# =============================================================================


class TestCollectFileModifications:
    """Tests for _collect_file_modifications helper."""

    def test_empty_messages(self):
        result = _make_result(0)
        acc: dict[str, set[int]] = {}
        _collect_file_modifications(result, acc)
        assert acc == {}

    def test_write_and_edit(self):
        result = _make_result(0, [("Write", "a.py"), ("Edit", "b.py")])
        acc: dict[str, set[int]] = {}
        _collect_file_modifications(result, acc)
        assert acc == {"a.py": {0}, "b.py": {0}}

    def test_nested_sub_results(self):
        grandchild = ACExecutionResult(
            ac_index=10000,
            ac_content="grandchild",
            success=True,
            messages=(
                AgentMessage(
                    type="assistant",
                    content="w",
                    tool_name="Edit",
                    data={"tool_input": {"file_path": "deep.py"}},
                ),
            ),
        )
        sub = ACExecutionResult(
            ac_index=100,
            ac_content="sub",
            success=True,
            is_decomposed=True,
            sub_results=(grandchild,),
        )
        parent = _make_result(0, [("Write", "top.py")], sub_results=[sub])
        acc: dict[str, set[int]] = {}
        _collect_file_modifications(parent, acc)
        assert acc == {"top.py": {0}, "deep.py": {0}}


# =============================================================================
# _build_review_prompt Tests
# =============================================================================


class TestBuildReviewPrompt:
    """Tests for _build_review_prompt."""

    def test_basic_prompt(self):
        conflicts = [
            FileConflict(file_path="src/app.py", ac_indices=(0, 1)),
        ]
        level_ctx = LevelContext(
            level_number=1,
            completed_acs=(
                ACContextSummary(ac_index=0, ac_content="Create model", success=True),
                ACContextSummary(ac_index=1, ac_content="Create routes", success=True),
            ),
        )
        prompt = _build_review_prompt(conflicts, level_ctx, 1)

        assert "integration_passed" not in prompt
        assert "Respond with the JSON block after completing your review and any fixes." in prompt
        assert "Level 1" in prompt
        assert "src/app.py" in prompt
        assert "AC 1" in prompt
        assert "AC 2" in prompt
        assert "Read tool" in prompt
        assert "git diff" in prompt

    def test_multiple_conflicts(self):
        conflicts = [
            FileConflict(file_path="a.py", ac_indices=(0, 2)),
            FileConflict(file_path="b.py", ac_indices=(1, 2)),
        ]
        level_ctx = LevelContext(level_number=2, completed_acs=())
        prompt = _build_review_prompt(conflicts, level_ctx, 2)
        assert "a.py" in prompt
        assert "b.py" in prompt

    def test_integration_contract_adds_whole_product_review(self):
        level_ctx = LevelContext(level_number=1, completed_acs=())
        prompt = _build_review_prompt(
            [],
            level_ctx,
            1,
            integration_context="Goal\nBuild a cohesive application",
        )

        assert '"integration_passed": false' in prompt
        assert "Whole Product Integration Contract" in prompt
        assert "Build a cohesive application" in prompt
        assert "end-to-end user flow" in prompt


# =============================================================================
# _parse_review_response Tests
# =============================================================================


class TestParseReviewResponse:
    """Tests for _parse_review_response."""

    def test_valid_json_response(self):
        response = """I've reviewed the conflicts.

```json
{
  "review_summary": "Merged duplicate imports",
  "fixes_applied": ["Combined import statements in app.py"],
  "warnings_for_next_level": ["Check route registration"],
  "conflicts_resolved": ["src/app.py"]
}
```
"""
        conflicts = [FileConflict(file_path="src/app.py", ac_indices=(0, 1))]
        review = _parse_review_response(response, conflicts, 1, 3.5, "sess_1")

        assert review.level_number == 1
        assert review.review_summary == "Merged duplicate imports"
        assert review.fixes_applied == ("Combined import statements in app.py",)
        assert review.warnings_for_next_level == ("Check route registration",)
        assert review.duration_seconds == 3.5
        assert review.session_id == "sess_1"
        assert review.conflicts_detected[0].resolved is True

    def test_carries_session_scope_metadata(self):
        response = '{"review_summary": "Scoped review", "conflicts_resolved": []}'
        review = _parse_review_response(
            response,
            [],
            2,
            1.25,
            "sess_2",
            session_scope_id="exec_scope_level_2_coordinator_reconciliation",
            session_state_path=(
                "execution.workflows.exec_scope.levels.level_2.coordinator_reconciliation_session"
            ),
        )

        assert review.session_scope_id == "exec_scope_level_2_coordinator_reconciliation"
        assert (
            review.session_state_path == "execution.workflows.exec_scope.levels.level_2."
            "coordinator_reconciliation_session"
        )

    def test_bare_json_response(self):
        response = '{"review_summary": "All good", "fixes_applied": [], "warnings_for_next_level": [], "conflicts_resolved": []}'
        review = _parse_review_response(response, [], 2, 1.0, None)
        assert review.review_summary == "All good"

    def test_invalid_json_fallback(self):
        response = "I couldn't parse anything, but here's my review."
        review = _parse_review_response(response, [], 1, 2.0, None)
        assert review.review_summary == "Coordinator review failed: unusable review output"

    def test_empty_response_fallback(self):
        review = _parse_review_response("", [], 1, 0.5, None)
        assert review.review_summary == "Coordinator review failed: unusable review output"

    def test_unresolved_conflicts_stay_unresolved(self):
        response = '```json\n{"review_summary": "x", "fixes_applied": [], "warnings_for_next_level": [], "conflicts_resolved": ["a.py"]}\n```'
        conflicts = [
            FileConflict(file_path="a.py", ac_indices=(0, 1)),
            FileConflict(file_path="b.py", ac_indices=(0, 2)),
        ]
        review = _parse_review_response(response, conflicts, 1, 1.0, None)
        assert review.conflicts_detected[0].resolved is True
        assert review.conflicts_detected[1].resolved is False

    def test_partial_json_missing_fields(self):
        response = '```json\n{"review_summary": "partial"}\n```'
        review = _parse_review_response(response, [], 1, 1.0, None)
        assert review.review_summary == "partial"
        assert review.fixes_applied == ()
        assert review.warnings_for_next_level == ()


class TestRunReview:
    """Tests for LevelCoordinator.run_review()."""

    @pytest.mark.asyncio
    async def test_long_seed_keeps_all_sections_in_runtime_prompt(self) -> None:
        from ouroboros.core.seed import Seed
        from ouroboros.execution.integration_ownership import build_integration_contract

        scope = {
            "goal": "Review the assembly",
            "constraints": ["가" * 4_001] * 8 + ["Keep local edits"],
            "acceptance_criteria": ["The controls work", "The shell works"],
            "assumptions": ["Desktop only"],
            "expected_experience": ["Instant startup"],
        }
        seed = Seed.from_dict(
            {
                "goal": scope["goal"],
                "constraints": scope["constraints"],
                "acceptance_criteria": scope["acceptance_criteria"],
                "sourced_scope": scope,
                "requester_answers": [{"question": "OS?", "answer": "Linux"}],
                "ontology_schema": {"name": "App", "description": "Test"},
                "metadata": {"ambiguity_score": 0.1},
            }
        )
        contract = build_integration_contract(seed)
        assert contract.constraints[0] == "가" * 3_997 + "..."
        runtime = _StubCoordinatorRuntime(
            (
                AgentMessage(
                    type="result",
                    content='{"integration_passed":true,"review_summary":"OK","fixes_applied":[],"warnings_for_next_level":[],"conflicts_resolved":[]}',
                    data={"subtype": "success"},
                ),
            )
        )
        await LevelCoordinator(runtime).run_review(
            execution_id="exec_long_seed",
            conflicts=[FileConflict(file_path="(assembled product)", ac_indices=(0, 1))],
            level_context=LevelContext(level_number=2, completed_acs=()),
            level_number=2,
            integration_context=contract.to_prompt_text(),
        )

        assert len(runtime.calls) == 1
        prompt = str(runtime.calls[0]["prompt"])
        assert "exactly one JSON object" in prompt
        assert "one fenced block labeled json" in prompt
        assert "Do not add prose before or after it, or any additional blocks." in prompt
        block = prompt.split("## Whole Product Integration Contract\n", 1)[1].split(
            "\n\n## Integration Review", 1
        )[0]
        assert len(block) == 32_000
        assert "- Keep local edits" in block
        assert "Acceptance criteria\n- The controls work\n- The shell works" in block
        assert "Assumptions\n- Desktop only" in block
        assert "Requester answers\n- OS?: Linux" in block
        assert "Expected experience\n- Instant startup" in block

    @pytest.mark.asyncio
    async def test_review_usage_is_included_in_generation_total(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ):
        from ouroboros.evolution import provider_usage as provider_usage_module
        from ouroboros.evolution.provider_usage import capture_generation_provider_usage

        runtime_class = (
            f"{_StubCoordinatorRuntime.__module__}.{_StubCoordinatorRuntime.__qualname__}"
        )
        monkeypatch.setitem(
            provider_usage_module._AGENT_RUNTIME_SCHEMAS,
            runtime_class,
            provider_usage_module._AgentRuntimeSchema(
                schema_id="test.coordinator_runtime.v1",
                runtime_backend="opencode",
                runtime_handle_backend="opencode",
                setting_kinds={"fixture": "text"},
            ),
        )

        runtime = _StubCoordinatorRuntime(
            (
                AgentMessage(
                    type="result",
                    content='{"review_summary":"Reviewed","fixes_applied":[],"warnings_for_next_level":[],"conflicts_resolved":[]}',
                    data={
                        "subtype": "success",
                        "model_observation": {"effective_model": "test-model"},
                        "usage": {"total_tokens": 80},
                    },
                ),
            )
        )
        runtime.llm_backend = "test-provider"
        runtime._model = "test-model"
        coordinator = LevelCoordinator(runtime)

        with capture_generation_provider_usage() as capture:
            await coordinator.run_review(
                execution_id="exec_measured",
                conflicts=[FileConflict(file_path="src/app.py", ac_indices=(0, 1))],
                level_context=LevelContext(level_number=1, completed_acs=()),
                level_number=1,
            )

        summary = capture.summary()
        assert summary.complete is True
        assert summary.call_count == 1
        assert summary.token_spend == 80

    @pytest.mark.asyncio
    async def test_run_review_announces_param_degradation(self):
        runtime = _StubCoordinatorRuntime(
            (
                AgentMessage(
                    type="result",
                    content='{"review_summary":"Reviewed","fixes_applied":[],"warnings_for_next_level":[],"conflicts_resolved":[]}',
                    data={"subtype": "success"},
                ),
            )
        )
        runtime.capabilities = RuntimeCapabilities(
            skill_dispatch=True,
            targeted_resume=True,
            structured_output=True,
            system_prompt_support=ParamSupport.TRANSLATED,
        )
        coordinator = LevelCoordinator(runtime)

        await coordinator.run_review(
            execution_id="exec_degrade",
            conflicts=[FileConflict(file_path="src/app.py", ac_indices=(0, 1))],
            level_context=LevelContext(level_number=1, completed_acs=()),
            level_number=1,
        )

        assert ("system_prompt", ParamSupport.TRANSLATED.value) in (
            coordinator._announced_param_degradations
        )

    @pytest.mark.asyncio
    async def test_run_review_uses_fresh_level_scoped_runtime_handle(self):
        runtime = _StubCoordinatorRuntime(
            (
                AgentMessage(
                    type="assistant",
                    content="Reviewing conflicts",
                    resume_handle=RuntimeHandle(
                        backend="opencode",
                        kind="level_coordinator",
                        native_session_id="coord-level-1",
                        cwd="/tmp/project",
                        approval_mode="acceptEdits",
                        metadata={
                            "scope": "level",
                            "level_number": 1,
                            "session_role": "coordinator",
                        },
                    ),
                ),
                AgentMessage(
                    type="result",
                    content='{"review_summary":"Resolved","fixes_applied":[],"warnings_for_next_level":[],"conflicts_resolved":[]}',
                    data={"subtype": "success"},
                    resume_handle=RuntimeHandle(
                        backend="opencode",
                        kind="level_coordinator",
                        native_session_id="coord-level-1",
                        cwd="/tmp/project",
                        approval_mode="acceptEdits",
                        metadata={
                            "scope": "level",
                            "level_number": 1,
                            "session_role": "coordinator",
                        },
                    ),
                ),
            )
        )
        coordinator = LevelCoordinator(runtime)
        level_ctx = LevelContext(level_number=1, completed_acs=())

        review = await coordinator.run_review(
            execution_id="exec_level_scope",
            conflicts=[FileConflict(file_path="src/app.py", ac_indices=(0, 1))],
            level_context=level_ctx,
            level_number=1,
        )

        assert review.review_summary == "Resolved"
        assert review.session_id == "coord-level-1"
        assert review.session_scope_id == "exec_level_scope_level_1_coordinator_reconciliation"
        assert (
            review.session_state_path == "execution.workflows.exec_level_scope.levels.level_1."
            "coordinator_reconciliation_session"
        )
        assert len(runtime.calls) == 1
        resume_handle = runtime.calls[0]["resume_handle"]
        assert isinstance(resume_handle, RuntimeHandle)
        assert resume_handle.native_session_id is None
        assert resume_handle.backend == "opencode"
        assert resume_handle.kind == "level_coordinator"
        assert resume_handle.cwd == "/tmp/project"
        assert resume_handle.approval_mode == "acceptEdits"
        assert resume_handle.metadata["scope"] == "level"
        assert resume_handle.metadata["execution_id"] == "exec_level_scope"
        assert resume_handle.metadata["level_number"] == 1
        assert resume_handle.metadata["session_role"] == "coordinator"
        assert (
            resume_handle.metadata["session_scope_id"]
            == "exec_level_scope_level_1_coordinator_reconciliation"
        )
        assert (
            resume_handle.metadata["session_state_path"]
            == "execution.workflows.exec_level_scope.levels.level_1."
            "coordinator_reconciliation_session"
        )

    @pytest.mark.asyncio
    async def test_frozen_reasoning_effort_survives_fresh_and_resumed_conflict_review(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A current config change cannot alter either coordinator provider effect."""

        runtime_handle = RuntimeHandle(
            backend="opencode",
            kind="level_coordinator",
            native_session_id="coord-effort-session",
            cwd="/tmp/project",
        )
        runtime = _StubCoordinatorRuntime(
            (
                AgentMessage(
                    type="result",
                    content=(
                        '{"review_summary":"Resolved","fixes_applied":[],'
                        '"warnings_for_next_level":[],"conflicts_resolved":[]}'
                    ),
                    data={"subtype": "success"},
                    resume_handle=runtime_handle,
                ),
            )
        )
        runtime.capabilities = RuntimeCapabilities(
            skill_dispatch=True,
            targeted_resume=True,
            structured_output=True,
            reasoning_effort_support=ParamSupport.NATIVE,
        )
        monkeypatch.setattr("ouroboros.config.get_agent_reasoning_effort", lambda: "high")
        coordinator = LevelCoordinator(runtime, reasoning_effort="low")
        conflict = FileConflict(file_path="src/shared.py", ac_indices=(0, 1))
        level_context = LevelContext(level_number=1, completed_acs=())

        first = await coordinator.run_review(
            execution_id="exec_effort",
            conflicts=[conflict],
            level_context=level_context,
            level_number=1,
        )
        await coordinator.run_review(
            execution_id="exec_effort",
            conflicts=[conflict],
            level_context=level_context,
            level_number=1,
            previous_review=first,
        )

        assert [call["reasoning_effort"] for call in runtime.calls] == ["low", "low"]
        assert runtime.calls[1]["resume_handle"].native_session_id == "coord-effort-session"


# =============================================================================
# build_context_prompt Integration with CoordinatorReview
# =============================================================================


class TestBuildContextPromptWithReview:
    """Tests that build_context_prompt() includes coordinator review."""

    def test_no_review(self):
        contexts = [
            LevelContext(
                level_number=1,
                completed_acs=(ACContextSummary(ac_index=0, ac_content="AC 1", success=True),),
            ),
        ]
        prompt = build_context_prompt(contexts)
        assert "Previous Work Context" in prompt
        assert "Coordinator Review" not in prompt

    def test_with_review(self):
        review = CoordinatorReview(
            level_number=1,
            review_summary="Fixed merge conflict in app.py",
            fixes_applied=("Merged imports",),
            warnings_for_next_level=("Register new routes in main.py",),
        )
        contexts = [
            LevelContext(
                level_number=1,
                completed_acs=(ACContextSummary(ac_index=0, ac_content="AC 1", success=True),),
                coordinator_review=review,
            ),
        ]
        prompt = build_context_prompt(contexts)
        assert "Coordinator Review (Level 1)" in prompt
        assert "Fixed merge conflict in app.py" in prompt
        assert "Merged imports" in prompt
        assert "WARNING: Register new routes in main.py" in prompt

    def test_review_with_empty_warnings(self):
        review = CoordinatorReview(
            level_number=1,
            review_summary="No issues found",
        )
        contexts = [
            LevelContext(
                level_number=1,
                completed_acs=(ACContextSummary(ac_index=0, ac_content="AC 1", success=True),),
                coordinator_review=review,
            ),
        ]
        prompt = build_context_prompt(contexts)
        assert "No issues found" in prompt
        assert "WARNING" not in prompt

    def test_multiple_levels_with_mixed_reviews(self):
        """Only levels with reviews include review sections."""
        review = CoordinatorReview(
            level_number=2,
            review_summary="Conflict resolved",
            warnings_for_next_level=("Watch out for X",),
        )
        contexts = [
            LevelContext(
                level_number=1,
                completed_acs=(ACContextSummary(ac_index=0, ac_content="AC 1", success=True),),
                # No coordinator_review
            ),
            LevelContext(
                level_number=2,
                completed_acs=(ACContextSummary(ac_index=1, ac_content="AC 2", success=True),),
                coordinator_review=review,
            ),
        ]
        prompt = build_context_prompt(contexts)
        assert "Coordinator Review (Level 2)" in prompt
        assert "Coordinator Review (Level 1)" not in prompt
        assert "Watch out for X" in prompt
