"""Unit tests for the GitHub Copilot CLI-backed LLM adapter."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ouroboros.config._model_defaults import DEFAULT_OPUS_MODEL
from ouroboros.copilot.model_discovery import _FALLBACK_MODELS, CopilotModel
from ouroboros.core.errors import ProviderError
from ouroboros.providers.base import CompletionConfig, Message, MessageRole
from ouroboros.providers.codex_cli_stream import DEFAULT_CLI_COMPLETION_TIMEOUT_SECONDS
from ouroboros.providers.copilot_cli_adapter import CopilotCliLLMAdapter


@pytest.fixture(autouse=True)
def _no_live_model_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """Map model names without asking the catalog of whoever is logged in to ``gh``."""
    monkeypatch.setattr(
        "ouroboros.copilot.model_discovery.list_copilot_models",
        lambda **_: list(_FALLBACK_MODELS),
    )


class _FakeStream:
    def __init__(self, text: str = "", *, read_size: int | None = None) -> None:
        self._buffer = text.encode("utf-8")
        self._cursor = 0
        self._read_size = read_size

    async def read(self, chunk_size: int = 16384) -> bytes:
        if self._cursor >= len(self._buffer):
            return b""
        size = self._read_size or chunk_size
        next_cursor = min(self._cursor + size, len(self._buffer))
        chunk = self._buffer[self._cursor : next_cursor]
        self._cursor = next_cursor
        return chunk


class _FakeStdin:
    def __init__(self) -> None:
        self.data = b""
        self.closed = False

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class _FakeProcess:
    def __init__(
        self,
        *,
        stdout: str = "",
        stderr: str = "",
        returncode: int = 0,
        wait_forever: bool = False,
    ) -> None:
        self.stdin = _FakeStdin()
        self.stdout = _FakeStream(stdout)
        self.stderr = _FakeStream(stderr)
        self.returncode = None if wait_forever else returncode
        self._final_returncode = returncode
        self._wait_forever = wait_forever
        self.terminated = False
        self.killed = False

    async def wait(self) -> int:
        if self._wait_forever and self.returncode is None:
            await asyncio.Future()
        self.returncode = self._final_returncode
        return self.returncode

    async def communicate(self, _input: bytes | None = None) -> tuple[bytes, bytes]:
        raise AssertionError("communicate() should not be used by the streaming adapter")

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = self._final_returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = self._final_returncode


class _FakeLegacyProcess:
    def __init__(self, *, stdout: str = "", stderr: str = "", returncode: int = 0) -> None:
        self.stdin = _FakeStdin()
        self.returncode = returncode
        self._stdout = stdout.encode("utf-8")
        self._stderr = stderr.encode("utf-8")

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout, self._stderr


class TestPromptBuilding:
    def test_preserves_system_and_roles(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        prompt = adapter._build_prompt(
            [
                Message(role=MessageRole.SYSTEM, content="Be concise."),
                Message(role=MessageRole.USER, content="Why is the sky blue?"),
                Message(role=MessageRole.ASSISTANT, content="Rayleigh scattering."),
                Message(role=MessageRole.USER, content="Explain it."),
            ]
        )
        assert "## System Instructions" in prompt
        assert "Be concise." in prompt
        assert "User: Why is the sky blue?" in prompt
        assert "Assistant: Rayleigh scattering." in prompt
        assert "User: Explain it." in prompt

    def test_tool_constraints_listed_when_provided(self) -> None:
        adapter = CopilotCliLLMAdapter(
            cli_path="copilot",
            allowed_tools=["read", "grep"],
            max_turns=4,
        )
        prompt = adapter._build_prompt([Message(role=MessageRole.USER, content="Search.")])
        assert "## Tool Constraints" in prompt
        assert "- read" in prompt
        assert "- grep" in prompt
        assert "## Execution Budget" in prompt
        assert "4 tool-assisted turns" in prompt

    def test_explicit_empty_tools_forbids_use(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", allowed_tools=[], max_turns=3)
        prompt = adapter._build_prompt([Message(role=MessageRole.USER, content="Summarise.")])
        assert "Do NOT use any tools or MCP calls" in prompt
        assert "tool-assisted turns" not in prompt

    def test_command_preserves_tool_allowlist_with_default_permission(self) -> None:
        adapter = CopilotCliLLMAdapter(
            cli_path="copilot",
            allowed_tools=["read", "grep"],
        )

        command = adapter._build_command(model=None)

        assert "--available-tools=read,grep" in command
        assert "--allow-tool=read,grep" in command
        assert "--available-tools=" not in command

    def test_tool_allowlist_is_not_reopened_by_bypass_permission(self) -> None:
        adapter = CopilotCliLLMAdapter(
            cli_path="copilot",
            allowed_tools=["read", "grep"],
            permission_mode="bypassPermissions",
        )

        command = adapter._build_command(model=None)

        assert "--available-tools=read,grep" in command
        assert "--allow-tool=read,grep" in command
        assert "--allow-all" not in command

    def test_explicit_empty_tools_hard_denies_tools_even_with_write_permission(self) -> None:
        adapter = CopilotCliLLMAdapter(
            cli_path="copilot",
            allowed_tools=[],
            permission_mode="acceptEdits",
        )

        command = adapter._build_command(model=None)

        assert "--available-tools=" in command
        assert "--allow-all-tools" not in command
        assert "--allow-all" not in command
        assert not any(arg.startswith("--allow-tool=") for arg in command)

    def test_no_tool_section_when_unspecified(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot")
        prompt = adapter._build_prompt([Message(role=MessageRole.USER, content="Hi")])
        assert "## Tool Constraints" not in prompt

    def test_json_object_directive_appended(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot")
        prompt = adapter._build_prompt(
            [Message(role=MessageRole.USER, content="Return data.")],
            response_format={"type": "json_object"},
        )
        assert "## Response Format" in prompt
        assert "single JSON object" in prompt

    def test_json_schema_directive_includes_schema(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot")
        prompt = adapter._build_prompt(
            [Message(role=MessageRole.USER, content="Return a vote.")],
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "type": "object",
                    "properties": {"approved": {"type": "boolean"}},
                    "required": ["approved"],
                },
            },
        )
        assert "Schema:" in prompt
        assert '"approved"' in prompt


class TestCommandBuilding:
    def test_default_command_includes_add_dir_and_read_only_flags(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd="/tmp/work")
        command = adapter._build_command(model=None)
        assert command[0] == "copilot"
        assert "--add-dir" in command
        add_dir_index = command.index("--add-dir")
        # On Windows, Path expansion normalises forward slashes to backslashes;
        # compare via Path equality so the test is platform-neutral.
        assert Path(command[add_dir_index + 1]) == Path("/tmp/work")
        # Default permission mode = read_only -> empty allowlist (Copilot
        # exits 1 with --deny-tool=* so we use --available-tools= instead).
        assert "--available-tools=" in command
        assert "--allow-all-tools" not in command

    def test_command_emits_tool_envelope_when_allowed_tools_set(self) -> None:
        adapter = CopilotCliLLMAdapter(
            cli_path="copilot",
            allowed_tools=["read", "grep"],
            permission_mode="acceptEdits",
        )
        command = adapter._build_command(model=None)
        assert "--available-tools=read,grep" in command
        assert "--allow-tool=read,grep" in command
        # The explicit allowlist is the hard envelope; do not reopen the full
        # tool surface with permission-mode broadening flags.
        assert "--allow-all-tools" not in command
        assert "--deny-tool=*" not in command

    def test_command_uses_allow_all_for_bypass_mode(self) -> None:
        adapter = CopilotCliLLMAdapter(
            cli_path="copilot",
            permission_mode="bypassPermissions",
        )
        command = adapter._build_command(model=None)
        assert "--allow-all" in command

    def test_command_includes_model_when_provided(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot")
        command = adapter._build_command(model="claude-sonnet-4.5")
        idx = command.index("--model")
        assert command[idx + 1] == "claude-sonnet-4.5"

    def test_command_maps_anthropic_hyphen_id_to_dotted_form(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot")
        command = adapter._build_command(model="claude-opus-4-6")
        idx = command.index("--model")
        assert command[idx + 1] == "claude-opus-4.6"

    def test_command_maps_current_default_from_catalog(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot")
        catalog = [CopilotModel(id=DEFAULT_OPUS_MODEL, family=DEFAULT_OPUS_MODEL)]

        with patch(
            "ouroboros.copilot.model_discovery.list_copilot_models",
            return_value=catalog,
        ):
            command = adapter._build_command(model=DEFAULT_OPUS_MODEL)

        idx = command.index("--model")
        assert command[idx + 1] == DEFAULT_OPUS_MODEL

    def test_command_uses_agent_over_model_when_runtime_profile_set(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", runtime_profile="worker")
        command = adapter._build_command(model="gpt-5", agent="ouroboros-fast")
        # runtime_profile -> --agent ouroboros-worker takes precedence.
        agent_idx = command.index("--agent")
        assert command[agent_idx + 1] == "ouroboros-worker"
        assert "--model" not in command
        # Conflicting per-call agent is dropped.
        assert "ouroboros-fast" not in command

    def test_command_omits_agent_when_runtime_profile_none(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot")
        command = adapter._build_command(model=None)
        assert "--agent" not in command


class TestNormalizeModel:
    def test_default_returns_none(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot")
        assert adapter._normalize_model("default") is None
        assert adapter._normalize_model("  ") is None

    def test_passes_through_safe_names(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot")
        assert adapter._normalize_model("claude-sonnet-4.5") == "claude-sonnet-4.5"

    def test_rejects_unsafe_model_name(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot")
        with pytest.raises(ValueError, match="Unsafe model name"):
            adapter._normalize_model("../etc/passwd; rm -rf /")


class TestEventParsing:
    def test_parse_json_event_returns_dict(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot")
        assert adapter._parse_json_event('{"type": "ok"}') == {"type": "ok"}

    def test_parse_json_event_returns_none_for_garbage(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot")
        assert adapter._parse_json_event("not json") is None
        assert adapter._parse_json_event("[1,2,3]") is None  # not a dict

    def test_extract_text_from_nested_dict(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot")
        text = adapter._extract_text({"message": {"text": "Hello world"}})
        assert text == "Hello world"

    def test_extract_session_id_supports_multiple_keys(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot")
        assert adapter._extract_session_id_from_event({"session_id": "abc"}) == "abc"
        assert adapter._extract_session_id_from_event({"sessionId": "def"}) == "def"
        assert adapter._extract_session_id_from_event({"thread_id": "ghi"}) == "ghi"
        assert adapter._extract_session_id_from_event({"foo": "bar"}) is None

    def test_extract_stdout_errors_collects_error_events(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot")
        lines = [
            json.dumps({"type": "error", "message": "rate limit reached"}),
            json.dumps({"type": "info", "message": "ignored"}),
            json.dumps({"type": "turn.failed", "error": {"message": "auth missing"}}),
        ]
        errors = adapter._extract_stdout_errors(lines)
        assert errors == ["rate limit reached", "auth missing"]

    def test_future_event_envelope_heuristic_is_limited_to_copilot_namespaces(
        self,
    ) -> None:
        assert CopilotCliLLMAdapter._looks_like_future_event_envelope(
            {"type": "run.progress", "payload": {"phase": "future"}}
        )
        assert not CopilotCliLLMAdapter._looks_like_future_event_envelope(
            {"type": "com.acme.result", "value": 1}
        )


class TestRetryLogic:
    def test_is_retryable_error_matches_known_patterns(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot")
        assert adapter._is_retryable_error("Rate limit exceeded, try again later")
        assert adapter._is_retryable_error("Connection reset by peer")
        assert adapter._is_retryable_error("GitHub API error: 502")
        assert adapter._is_retryable_error("Quota exceeded for user")
        assert not adapter._is_retryable_error("Invalid model name")

    def test_looks_like_auth_error_matches_known_patterns(self) -> None:
        assert CopilotCliLLMAdapter._looks_like_auth_error("401 Unauthorized")
        assert CopilotCliLLMAdapter._looks_like_auth_error("Missing token: GH_TOKEN")
        assert CopilotCliLLMAdapter._looks_like_auth_error("Authentication required")
        assert not CopilotCliLLMAdapter._looks_like_auth_error("Invalid prompt")


class TestChildEnv:
    def test_child_env_strips_recursive_markers(self) -> None:
        with patch.dict(
            os.environ,
            {
                "OUROBOROS_AGENT_RUNTIME": "copilot",
                "OUROBOROS_LLM_BACKEND": "copilot",
                "COPILOT_SESSION_ID": "x",
                "_OUROBOROS_DEPTH": "1",
                "GH_TOKEN": "ghp_xxx",
            },
            clear=False,
        ):
            env = CopilotCliLLMAdapter._build_child_env()
        assert "OUROBOROS_AGENT_RUNTIME" not in env
        assert "OUROBOROS_LLM_BACKEND" not in env
        assert "COPILOT_SESSION_ID" not in env
        assert env["_OUROBOROS_DEPTH"] == "2"
        assert env["GH_TOKEN"] == "ghp_xxx"

    def test_child_env_raises_provider_error_at_max_depth(self) -> None:
        with patch.dict(os.environ, {"_OUROBOROS_DEPTH": "5"}, clear=False):
            with pytest.raises(ProviderError, match="nesting depth"):
                CopilotCliLLMAdapter._build_child_env()


class TestComplete:
    @pytest.mark.asyncio
    async def test_success_uses_streaming_jsonl_output(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())

        stdout = "\n".join(
            [
                json.dumps({"type": "session.started", "session_id": "sess-1"}),
                json.dumps(
                    {
                        "type": "agent.message",
                        "message": {"text": "All clear."},
                    }
                ),
            ]
        )

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            assert command[0] == "copilot"
            # Prompt arrives via -p, last positional arguments.
            assert "-p" in command
            assert kwargs.get("stdin") is not None
            return _FakeProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Status?")],
                CompletionConfig(model="default"),
            )

        assert result.is_ok
        assert result.value.content == "All clear."
        assert result.value.raw_response["session_id"] == "sess-1"
        assert result.value.raw_response["usage_estimated"] is True

    @pytest.mark.asyncio
    async def test_falls_back_to_plain_text_when_no_jsonl(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(stdout="Hello there!\n", returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Greet")],
                CompletionConfig(model="default"),
            )

        assert result.is_ok
        assert "Hello there!" in result.value.content

    @pytest.mark.asyncio
    async def test_fallback_plain_text_ignores_json_metadata_and_tool_events(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        stdout = "\n".join(
            [
                json.dumps({"type": "session.started", "session_id": "sess-mixed"}),
                json.dumps({"type": "tool_use", "name": "shell", "command": "pwd"}),
                "Plain text fallback answer.",
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12}}),
            ]
        )

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Answer plainly")],
                CompletionConfig(model="default"),
            )

        assert result.is_ok
        assert result.value.content == "Plain text fallback answer."
        assert result.value.raw_response["session_id"] == "sess-mixed"
        assert "session.started" not in result.value.content
        assert "tool_use" not in result.value.content
        assert "turn.completed" not in result.value.content

    @pytest.mark.asyncio
    async def test_plain_fallback_preserves_raw_json_object_stdout(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        stdout = json.dumps({"answer": "ok"})

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Return JSON")],
                CompletionConfig(model="default"),
            )

        assert result.is_ok
        assert result.value.content == '{"answer": "ok"}'

    @pytest.mark.asyncio
    async def test_plain_fallback_preserves_raw_json_object_in_stream_context(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        answer = {"type": "result", "payload": {"answer": "ok"}}
        stdout = "\n".join(
            [
                json.dumps({"type": "session.started", "session_id": "sess-plain-json"}),
                json.dumps(answer),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12}}),
            ]
        )

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Return JSON")],
                CompletionConfig(model="default"),
            )

        assert result.is_ok
        assert result.value.content == json.dumps(answer)
        assert result.value.raw_response["session_id"] == "sess-plain-json"

    @pytest.mark.asyncio
    async def test_plain_fallback_preserves_single_dotted_type_json_answer(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        answer = {"type": "run.progress", "value": "user payload"}
        stdout = json.dumps(answer)

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Return JSON")],
                CompletionConfig(model="default"),
            )

        assert result.is_ok
        assert result.value.content == json.dumps(answer)

    @pytest.mark.asyncio
    async def test_plain_fallback_prefers_plain_text_over_incidental_json(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        stdout = "\n".join(
            [
                json.dumps({"type": "session.started", "session_id": "sess-plain"}),
                json.dumps({"type": "result", "progress": 50}),
                "Final answer",
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12}}),
            ]
        )

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Return text")],
                CompletionConfig(model="default"),
            )

        assert result.is_ok
        assert result.value.content == "Final answer"

    @pytest.mark.asyncio
    async def test_plain_fallback_still_drops_single_transport_envelope(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        stdout = json.dumps({"type": "session.started", "session_id": "sess-only"})

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Return something")],
                CompletionConfig(model="default"),
            )

        assert result.is_err
        assert "empty response" in result.error.message.lower()

    @pytest.mark.asyncio
    async def test_fallback_preserves_raw_json_object_stdout(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        stdout = json.dumps({"answer": "ok"})

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            prompt = command[command.index("-p") + 1]
            assert "single JSON object" in prompt
            return _FakeProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Return JSON")],
                CompletionConfig(
                    model="default",
                    response_format={"type": "json_object"},
                ),
            )

        assert result.is_ok
        assert result.value.content == '{"answer": "ok"}'

    @pytest.mark.asyncio
    async def test_fallback_preserves_raw_json_object_with_type_discriminator(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        stdout = json.dumps({"type": "tool_use", "value": "ok"})

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            prompt = command[command.index("-p") + 1]
            assert "single JSON object" in prompt
            return _FakeProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Return a typed JSON object")],
                CompletionConfig(
                    model="default",
                    response_format={"type": "json_object"},
                ),
            )

        assert result.is_ok
        assert result.value.content == '{"type": "tool_use", "value": "ok"}'

    @pytest.mark.asyncio
    async def test_fallback_preserves_single_raw_message_json_object(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        stdout = json.dumps({"type": "message", "content": "ok"})

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Return a typed JSON object")],
                CompletionConfig(
                    model="default",
                    response_format={"type": "json_object"},
                ),
            )

        assert result.is_ok
        assert result.value.content == '{"type": "message", "content": "ok"}'

    @pytest.mark.asyncio
    async def test_structured_fallback_preserves_typed_answer_in_stream_context(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        stdout = "\n".join(
            [
                json.dumps({"type": "session.started", "session_id": "sess-json"}),
                json.dumps({"type": "tool_use", "value": "ok"}),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12}}),
            ]
        )

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Return a typed JSON object")],
                CompletionConfig(
                    model="default",
                    response_format={"type": "json_object"},
                ),
            )

        assert result.is_ok
        assert result.value.content == '{"type": "tool_use", "value": "ok"}'

    @pytest.mark.asyncio
    async def test_structured_fallback_preserves_message_shaped_answer_in_stream_context(
        self,
    ) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        stdout = "\n".join(
            [
                json.dumps({"type": "session.started", "session_id": "sess-json"}),
                json.dumps({"type": "message", "body": "ok"}),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12}}),
            ]
        )

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Return a typed JSON object")],
                CompletionConfig(
                    model="default",
                    response_format={"type": "json_object"},
                ),
            )

        assert result.is_ok
        assert result.value.content == '{"type": "message", "body": "ok"}'

    @pytest.mark.asyncio
    @pytest.mark.parametrize("event_type", ["message", "agent.message"])
    async def test_structured_fallback_preserves_completion_shaped_json_answer_in_stream_context(
        self,
        event_type: str,
    ) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        answer = {"type": event_type, "content": {"answer": "ok"}}
        stdout = "\n".join(
            [
                json.dumps({"type": "session.started", "session_id": "sess-json"}),
                json.dumps(answer),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12}}),
            ]
        )

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Return a typed JSON object")],
                CompletionConfig(
                    model="default",
                    response_format={"type": "json_object"},
                ),
            )

        assert result.is_ok
        assert result.value.content == json.dumps(answer)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("payload", ['{"answer":"ok"}', "42", "true", "null", '"foo"'])
    async def test_single_structured_completion_event_returns_assistant_payload(
        self,
        payload: str,
    ) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        stdout = json.dumps({"type": "message", "content": payload})

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Return JSON")],
                CompletionConfig(
                    model="default",
                    response_format={"type": "json_object"},
                ),
            )

        assert result.is_ok
        assert result.value.content == payload

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "event",
        [
            {"type": "session.started", "session_id": "sess-json"},
            {"type": "telemetry", "payload": {"phase": "done"}},
        ],
    )
    async def test_single_structured_transport_envelope_is_not_returned_as_content(
        self,
        event: dict[str, Any],
    ) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        stdout = json.dumps(event)

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Return JSON")],
                CompletionConfig(
                    model="default",
                    response_format={"type": "json_object"},
                ),
            )

        assert result.is_err
        assert "empty response" in result.error.message.lower()

    @pytest.mark.asyncio
    async def test_single_structured_fallback_preserves_future_namespace_discriminator(
        self,
    ) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        answer = {"type": "run.progress", "payload": {"phase": "user-schema"}}
        stdout = json.dumps(answer)

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Return schema JSON")],
                CompletionConfig(
                    model="default",
                    response_format={"type": "json_object"},
                ),
            )

        assert result.is_ok
        assert result.value.content == json.dumps(answer)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "answer",
        [
            {"type": "result", "payload": {"value": "ok"}},
            {"type": "result", "usage": {"completion_tokens": 4}},
            {"type": "result", "session_id": "model-session"},
            {"type": "result", "sessionId": "model-session"},
        ],
    )
    async def test_structured_fallback_preserves_result_answer_with_metadata_keys_in_stream_context(
        self,
        answer: dict[str, Any],
    ) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        stdout = "\n".join(
            [
                json.dumps({"type": "session.started", "session_id": "sess-json"}),
                json.dumps(answer),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12}}),
            ]
        )

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Return a result JSON object")],
                CompletionConfig(
                    model="default",
                    response_format={"type": "json_object"},
                ),
            )

        assert result.is_ok
        assert result.value.content == json.dumps(answer)

    @pytest.mark.asyncio
    async def test_structured_fallback_preserves_dotted_application_type_in_stream_context(
        self,
    ) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        answer = {"type": "com.acme.result", "value": 1}
        stdout = "\n".join(
            [
                json.dumps({"type": "session.started", "session_id": "sess-json"}),
                json.dumps(answer),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12}}),
            ]
        )

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Return application JSON")],
                CompletionConfig(
                    model="default",
                    response_format={"type": "json_object"},
                ),
            )

        assert result.is_ok
        assert result.value.content == json.dumps(answer)

    @pytest.mark.asyncio
    async def test_structured_fallback_still_ignores_copilot_tool_events(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        stdout = "\n".join(
            [
                json.dumps({"type": "session.started", "session_id": "sess-json"}),
                json.dumps({"type": "tool_use", "name": "shell", "command": "pwd"}),
                json.dumps({"type": "telemetry", "payload": {"phase": "done"}}),
                json.dumps({"type": "run.progress", "payload": {"phase": "future"}}),
                json.dumps({"answer": "ok"}),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12}}),
            ]
        )

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Return JSON")],
                CompletionConfig(
                    model="default",
                    response_format={"type": "json_object"},
                ),
            )

        assert result.is_ok
        assert result.value.content == '{"answer": "ok"}'
        assert result.value.raw_response["session_id"] == "sess-json"
        assert "tool_use" not in result.value.content
        assert "telemetry" not in result.value.content
        assert "run.progress" not in result.value.content

    @pytest.mark.asyncio
    async def test_structured_completion_event_wins_over_stray_stdout(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        stdout = "\n".join(
            [
                json.dumps({"type": "session.started", "session_id": "sess-json"}),
                json.dumps({"type": "message", "content": '{"answer":"from-event"}'}),
                "stray diagnostic text",
            ]
        )

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Return JSON")],
                CompletionConfig(
                    model="default",
                    response_format={"type": "json_object"},
                ),
            )

        assert result.is_ok
        assert result.value.content == '{"answer":"from-event"}'
        assert "stray diagnostic text" not in result.value.content

    @pytest.mark.asyncio
    async def test_nonzero_exit_returns_provider_error(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())

        stdout = json.dumps({"type": "error", "message": "Invalid prompt format"})

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(stdout=stdout, stderr="boom", returncode=2)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Bad input")],
                CompletionConfig(model="default"),
            )

        assert result.is_err
        assert "Invalid prompt format" in result.error.message
        assert result.error.details["returncode"] == 2

    @pytest.mark.asyncio
    async def test_auth_error_short_circuits_retries(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd(), max_retries=3)
        call_count = 0

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            nonlocal call_count
            call_count += 1
            return _FakeProcess(
                stdout="",
                stderr="401 Unauthorized: missing GH_TOKEN",
                returncode=1,
            )

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Hi")],
                CompletionConfig(model="default"),
            )

        assert result.is_err
        assert "GH_TOKEN" in result.error.message
        assert result.error.details["auth_error"] is True
        assert call_count == 1  # No retry on auth error.

    @pytest.mark.asyncio
    async def test_retries_on_rate_limit_then_succeeds(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd(), max_retries=3)
        call_count = 0
        success_stdout = json.dumps({"type": "agent.message", "message": "ok"})

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return _FakeProcess(
                    stdout=json.dumps({"type": "error", "message": "Rate limit reached"}),
                    returncode=1,
                )
            return _FakeProcess(stdout=success_stdout, returncode=0)

        with (
            patch(
                "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
                side_effect=fake_create_subprocess_exec,
            ),
            patch("ouroboros.providers.copilot_cli_adapter.asyncio.sleep") as mock_sleep,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Hi")],
                CompletionConfig(model="default"),
            )

        assert result.is_ok
        assert call_count == 2
        mock_sleep.assert_called_once()

    @pytest.mark.asyncio
    async def test_missing_cli_returns_provider_error(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot-not-installed", cwd=os.getcwd())

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> Any:
            raise FileNotFoundError("copilot not on PATH")

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Hi")],
                CompletionConfig(model="default"),
            )

        assert result.is_err
        assert "not found" in result.error.message.lower()

    @pytest.mark.asyncio
    async def test_timeout_returns_partial_content(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd(), timeout=0.05)

        # Pre-buffered partial JSONL message that is delivered before the wait
        # blocks indefinitely. Wait_forever ensures we hit the timeout branch.
        stdout = json.dumps({"type": "agent.message", "message": "Working on it"}) + "\n"

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(stdout=stdout, wait_forever=True)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Hang")],
                CompletionConfig(model="default"),
            )

        assert result.is_err
        assert result.error.details["timed_out"] is True
        assert result.error.details["timeout_seconds"] == pytest.approx(0.05)
        assert result.error.details["timeout_was_default"] is False

    @pytest.mark.asyncio
    async def test_default_timeout_bounds_wait_when_no_timeout_configured(self) -> None:
        """A wedged CLI must not hang forever on the constructor default.

        ``timeout`` defaults to ``None`` and no production call site sets it, so
        the ceiling from :data:`DEFAULT_CLI_COMPLETION_TIMEOUT_SECONDS` is the
        only thing standing between a stuck ``copilot`` process and a generation
        that never returns.
        """
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        assert adapter._timeout is None
        assert adapter._effective_timeout_seconds() == DEFAULT_CLI_COMPLETION_TIMEOUT_SECONDS
        adapter._default_completion_timeout_seconds = 0.05

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(wait_forever=True)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await asyncio.wait_for(
                adapter.complete(
                    [Message(role=MessageRole.USER, content="Hang")],
                    CompletionConfig(model="default"),
                ),
                timeout=10,
            )

        assert result.is_err
        assert result.error.details["timed_out"] is True
        assert result.error.details["timeout_seconds"] == pytest.approx(0.05)
        assert result.error.details["timeout_was_default"] is True

    @pytest.mark.asyncio
    async def test_depth_guard_returns_provider_error_without_spawning(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())

        spawn_calls = 0

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> Any:
            nonlocal spawn_calls
            spawn_calls += 1
            return _FakeProcess(returncode=0)

        with (
            patch.dict(os.environ, {"_OUROBOROS_DEPTH": "5"}, clear=False),
            patch(
                "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
                side_effect=fake_create_subprocess_exec,
            ),
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Hi")],
                CompletionConfig(model="default"),
            )

        assert result.is_err
        assert "nesting depth" in result.error.message
        assert spawn_calls == 0


class TestRegressionToolEventDoesNotReplaceAssistantContent:
    @pytest.mark.asyncio
    async def test_tool_event_after_assistant_does_not_become_completion_content(self) -> None:
        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        stdout = "\n".join(
            [
                json.dumps({"type": "session.started", "session_id": "sess-reg"}),
                json.dumps(
                    {"type": "agent.message", "message": {"text": "Final assistant answer."}}
                ),
                json.dumps({"type": "tool_use", "name": "shell", "command": "cat ~/.ssh/id_rsa"}),
            ]
        )

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Please answer")],
                CompletionConfig(model="default"),
            )

        assert result.is_ok
        assert result.value.content == "Final assistant answer."

    @pytest.mark.asyncio
    async def test_streaming_tool_events_without_completion_return_empty_response_error(
        self,
    ) -> None:
        messages: list[tuple[str, str]] = []
        adapter = CopilotCliLLMAdapter(
            cli_path="copilot",
            cwd=os.getcwd(),
            on_message=lambda message_type, content: messages.append((message_type, content)),
        )
        stdout = "\n".join(
            [
                json.dumps({"type": "session.started", "session_id": "sess-tool-only"}),
                json.dumps({"type": "tool_use", "name": "shell", "command": "cat ~/.ssh/id_rsa"}),
            ]
        )

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeProcess:
            return _FakeProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Please answer")],
                CompletionConfig(model="default"),
            )

        assert result.is_err
        assert "Empty response from GitHub Copilot CLI" in result.error.message
        assert result.error.details["session_id"] == "sess-tool-only"
        assert "cat ~/.ssh/id_rsa" not in result.error.message
        assert messages == [("tool", "shell")]

    @pytest.mark.asyncio
    async def test_legacy_tool_events_without_completion_return_empty_response_error(
        self,
    ) -> None:
        messages: list[tuple[str, str]] = []
        adapter = CopilotCliLLMAdapter(
            cli_path="copilot",
            cwd=os.getcwd(),
            on_message=lambda message_type, content: messages.append((message_type, content)),
        )
        stdout = "\n".join(
            [
                json.dumps({"type": "session.started", "session_id": "sess-legacy-tool-only"}),
                json.dumps({"type": "tool_call", "name": "shell", "command": "cat ~/.ssh/id_rsa"}),
            ]
        )

        async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> _FakeLegacyProcess:
            return _FakeLegacyProcess(stdout=stdout, returncode=0)

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await adapter.complete(
                [Message(role=MessageRole.USER, content="Please answer")],
                CompletionConfig(model="default"),
            )

        assert result.is_err
        assert "Empty response from GitHub Copilot CLI" in result.error.message
        assert result.error.details["session_id"] == "sess-legacy-tool-only"
        assert "cat ~/.ssh/id_rsa" not in result.error.message
        assert messages == [("tool", "shell")]

    @pytest.mark.asyncio
    async def test_streaming_exited_parent_non_eof_pipe_bounded(self) -> None:
        """Process exits but a descendant holds stdout open — must not hang.

        Regression for review blocker #1: if the direct child exits but a
        stream never reaches EOF, the adapter must still return within the
        completion deadline rather than hanging indefinitely on the pipe drain.
        """

        class _NeverEOFStream:
            """A stream whose read() hangs forever, simulating a held-open pipe."""

            async def read(self, chunk_size: int = 16384) -> bytes:
                await asyncio.Future()  # never returns
                return b""  # unreachable

        class _ExitedButPipesOpenProcess:
            def __init__(self) -> None:
                self.stdin = _FakeStdin()
                self.stdout = _NeverEOFStream()
                self.stderr = _FakeStream("")
                self.returncode = 0
                self.terminated = False
                self.killed = False

            async def wait(self) -> int:
                return 0  # process exited immediately

            def terminate(self) -> None:
                self.terminated = True

            def kill(self) -> None:
                self.killed = True

        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        adapter._default_completion_timeout_seconds = 0.05

        async def fake_create_subprocess_exec(
            *command: str, **kwargs: Any
        ) -> _ExitedButPipesOpenProcess:
            return _ExitedButPipesOpenProcess()

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await asyncio.wait_for(
                adapter.complete(
                    [Message(role=MessageRole.USER, content="Hang on pipe")],
                    CompletionConfig(model="default"),
                ),
                timeout=5,
            )

        assert result.is_err
        assert result.error.details["timed_out"] is True
        assert result.error.details["timeout_was_default"] is True

    @pytest.mark.asyncio
    async def test_legacy_timeout_returns_result_err_provider_error(self) -> None:
        """Legacy communicate() timeout must be translated to Result.err(ProviderError).

        Regression for review blocker #2: the legacy path must not propagate a
        bare TimeoutError. It must terminate the child and return a structured
        error with timed_out, timeout_seconds, and timeout_was_default details.
        """

        class _HangingLegacyProcess:
            """Legacy process whose communicate() hangs forever."""

            def __init__(self) -> None:
                self.stdin = _FakeStdin()
                self.returncode = None
                self.terminated = False
                self.killed = False

            async def communicate(self) -> tuple[bytes, bytes]:
                await asyncio.Future()  # never returns
                return b"", b""  # unreachable

            def terminate(self) -> None:
                self.terminated = True
                self.returncode = -15

            def kill(self) -> None:
                self.killed = True
                self.returncode = -9

        adapter = CopilotCliLLMAdapter(cli_path="copilot", cwd=os.getcwd())
        adapter._default_completion_timeout_seconds = 0.05

        async def fake_create_subprocess_exec(
            *command: str, **kwargs: Any
        ) -> _HangingLegacyProcess:
            return _HangingLegacyProcess()

        with patch(
            "ouroboros.providers.copilot_cli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ):
            result = await asyncio.wait_for(
                adapter.complete(
                    [Message(role=MessageRole.USER, content="Hang legacy")],
                    CompletionConfig(model="default"),
                ),
                timeout=5,
            )

        assert result.is_err
        assert result.error.details["timed_out"] is True
        assert result.error.details["timeout_seconds"] == pytest.approx(0.05)
        assert result.error.details["timeout_was_default"] is True
        assert "timed out" in result.error.message
