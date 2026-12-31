"""Mistral Vibe Code CLI programmatic runtime (3.x streaming messages)."""

from collections.abc import Mapping
import re
from typing import Any

from ouroboros.core.security import MAX_LLM_RESPONSE_LENGTH
from ouroboros.orchestrator.adapter import (
    AgentMessage,
    ParamSupport,
    RuntimeCapabilities,
    RuntimeHandle,
)
from ouroboros.orchestrator.codex_cli_runtime import (
    CodexCliRuntime,
    _CodexItemCorrelationScope,
    _CodexToolCall,
)
from ouroboros.runtime.child_env import DEFAULT_OUROBOROS_STRIP_KEYS, build_child_env

_TOOLS = {
    "Read": "read_file",
    "Write": "write_file",
    "Edit": "edit",
    "Bash": "bash",
    "WebFetch": "web_fetch",
}
_POLICIES = {"default": "ask", "acceptEdits": "accept-edits", "bypassPermissions": "auto-approve"}


class VibeCliRuntime(CodexCliRuntime):
    """Use the shared process, skill, watchdog and session lifecycle."""

    _runtime_handle_backend = "vibe_cli"
    _runtime_backend = "vibe"
    _requires_memory_gate = False
    _provider_name = "vibe_cli"
    _runtime_error_type = "VibeCliError"
    _log_namespace = "vibe_cli_runtime"
    _display_name = "Mistral Vibe CLI"
    _default_cli_name = "vibe"
    _default_llm_backend = "deferred"
    _tempfile_prefix = "ouroboros-vibe-"
    _requires_answer = True
    _accepts_tool_args = True
    _skills_package_uri = "packaged://ouroboros.vibe/skills"
    _max_resume_retries = 0

    @property
    def capabilities(self) -> RuntimeCapabilities:
        return RuntimeCapabilities(
            skill_dispatch=True,
            targeted_resume=True,
            structured_output=True,
            system_prompt_support=ParamSupport.TRANSLATED,
            tool_restriction_support=ParamSupport.TRANSLATED,
            empty_tool_restriction_support=ParamSupport.TRANSLATED,
        )

    def _resolve_permission_mode(self, permission_mode: str | None) -> str:
        if permission_mode is None:
            return "acceptEdits"
        if permission_mode not in _POLICIES:
            raise ValueError(f"Unsupported Vibe permission mode: {permission_mode!r}")
        return permission_mode

    def _build_permission_args(self) -> list[str]:
        return ["--approval-policy", _POLICIES[self._permission_mode]]

    def _get_configured_cli_path(self) -> str | None:
        from ouroboros.config import get_vibe_cli_path

        return get_vibe_cli_path()

    def _build_child_env(self) -> dict[str, str]:
        return build_child_env(
            strip_keys=DEFAULT_OUROBOROS_STRIP_KEYS,
            max_depth=5,
            depth_error_factory=lambda _, limit: RuntimeError(
                f"Maximum Ouroboros nesting depth ({limit}) exceeded"
            ),
        )

    def _build_command(
        self,
        output_last_message_path: str,
        *,
        resume_session_id: str | None = None,
        prompt: str | None = None,
        runtime_handle: RuntimeHandle | None = None,
        reasoning_effort: str | None = None,
        model: str | None = None,
        tools: list[str] | None = None,
    ) -> list[str]:
        self._reconcile_cli_executable_identity()
        resume_session_id = self._drift.retire_resume(resume_session_id, runtime_handle)
        args = [self._cli_path, "--output", "streaming", *self._build_permission_args()]
        # Existing sessions retain their own model. A bare -p reads stdin.
        selected = self._normalize_model(model if model is not None else self._model)
        if resume_session_id:
            args.append(f"--resume={resume_session_id}")
        elif selected:
            args.append(f"--model={selected}")
        if tools == []:
            args.extend(["--disabled-tools", "*"])
        elif tools:
            for name in tools:
                # Vibe also accepts regex/globs. Only forward literal names.
                if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
                    raise ValueError("Vibe tool names must be literal identifiers")
                args.append("--enabled-tools=" + _TOOLS.get(name, name))
        return [*args, "-p"]

    def _extract_event_session_id(self, event: Mapping[str, Any]) -> str | None:
        value = event.get("sessionId")
        return value if isinstance(value, str) and value else None

    def _update_last_content(self, last_content: str, message: AgentMessage) -> str:
        return (
            message.content
            if message.type == "assistant" and not message.tool_name
            else last_content
        )

    def _convert_event(
        self,
        event: dict[str, Any],
        current_handle: RuntimeHandle | None,
        *,
        item_scope: _CodexItemCorrelationScope | None = None,
    ) -> list[AgentMessage]:
        if event.get("type") == "effect":
            detail = event.get("detail")
            state = event.get("state")
            if not isinstance(detail, dict) or not isinstance(state, dict):
                return []
            name = detail.get("toolName")
            if not isinstance(name, str) or not name:
                return []
            # A single Vibe effect contains both the call and its disposition.
            # Only an explicit success for an executed, completed call proves success.
            call_id = event.get("toolCallId")
            arguments = detail.get("input")
            call = _CodexToolCall(
                tool_name="Bash" if name == "file_system.bash" else name,
                start_content=name,
                tool_call_id=call_id if isinstance(call_id, str) else None,
                tool_input=arguments if isinstance(arguments, dict) else {},
            )
            display = state.get("display")
            success = display.get("success") if isinstance(display, dict) else None
            error: bool | None = None
            if state.get("status") in ("failed", "cancelled", "denied") or success is False:
                error = True
            elif (
                state.get("status") == "completed"
                and state.get("decision") == "execute"
                and success is True
            ):
                error = False
            output = state.get("outputText")
            return [
                self._build_tool_start_message(call, current_handle),
                self._build_tool_result_message(
                    call,
                    metadata={
                        "output": output[:MAX_LLM_RESPONSE_LENGTH]
                        if isinstance(output, str)
                        else ""
                    },
                    is_error=error,
                    handle=current_handle,
                ),
            ]
        if event.get("type") != "message" or event.get("role") != "assistant":
            return []
        if event.get("generationStatus", "completed") != "completed":
            return []
        parts = event.get("content")
        if not isinstance(parts, list):
            return []
        text = "".join(
            p["text"]
            for p in parts
            if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
        )
        if not text:
            return []
        return [
            AgentMessage(
                type="assistant",
                content=text[:MAX_LLM_RESPONSE_LENGTH],
                resume_handle=current_handle,
            )
        ]
