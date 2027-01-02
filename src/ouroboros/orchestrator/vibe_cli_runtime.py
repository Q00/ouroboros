"""Mistral Vibe Code CLI programmatic runtime (3.x streaming messages)."""

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
import os
from pathlib import Path
import re
import shutil
from typing import Any

from ouroboros.core.security import MAX_LLM_RESPONSE_LENGTH
from ouroboros.orchestrator.adapter import (
    AgentMessage,
    ParamSupport,
    RuntimeCapabilities,
    RuntimeHandle,
)
from ouroboros.orchestrator.codex_cli_runtime import (
    _TOOL_STARTED_RUNTIME_EVENT_TYPE,
    CodexCliRuntime,
    _CodexItemCorrelationScope,
    _CodexToolCall,
)
from ouroboros.orchestrator.interview_session import InterviewSessionTransition
from ouroboros.orchestrator.runtime_drift import DRIFT_EPOCH_UNKNOWN
from ouroboros.router import Resolved
from ouroboros.runtime.child_env import DEFAULT_OUROBOROS_STRIP_KEYS, build_child_env

_TOOLS = {
    "Read": "read_file",
    "Write": "write_file",
    "Edit": "edit",
    "Bash": "bash",
    "WebFetch": "web_fetch",
}
_POLICIES = {"default": "ask", "acceptEdits": "accept-edits", "bypassPermissions": "auto-approve"}
_EXECUTABLE_KEY = "vibe_cli_executable_fingerprint"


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

    def _resolve_cli_path(self, cli_path: str | Path | None) -> str:
        """Keep the launch symlink visible to both the worker and executable checks."""
        if cli_path is None:
            cli_path = self._get_configured_cli_path() or self._default_cli_name
        candidate = os.path.expanduser(str(cli_path))
        # Check before Path strips the leading "./" from an explicit local path.
        if not os.path.dirname(candidate):
            found = shutil.which(candidate)
            if found is None:
                return candidate
            candidate = found
        return str(Path(candidate).absolute())

    async def _close_process_stdin(self, process: Any) -> None:
        # drain() can return with bytes queued below the high-water mark.
        # During shutdown a nonreading worker must not block wait_closed().
        transport = getattr(getattr(process, "stdin", None), "transport", None)
        if transport is not None and transport.get_write_buffer_size():
            transport.abort()
        await super()._close_process_stdin(process)

    def _build_child_env(self) -> dict[str, str]:
        return build_child_env(
            strip_keys=DEFAULT_OUROBOROS_STRIP_KEYS,
            max_depth=5,
            depth_error_factory=lambda _, limit: RuntimeError(
                f"Maximum Ouroboros nesting depth ({limit}) exceeded"
            ),
        )

    def _executable_fingerprint(self) -> str | None:
        # Both values are digests. The first covers the launch path and file
        # generation even for launchers that don't implement --version.
        snapshot = self._cli_executable_version_attestation_snapshot
        if snapshot is None or snapshot.nonexecuting_identity is None:
            return None
        return self._hash_json_payload((snapshot.nonexecuting_identity, snapshot.identity))

    def _build_runtime_handle(
        self,
        session_id: str | None,
        current_handle: RuntimeHandle | None = None,
        *,
        drift_epoch: int | None = None,
    ) -> RuntimeHandle | None:
        handle = super()._build_runtime_handle(session_id, current_handle, drift_epoch=drift_epoch)
        if handle is not None and drift_epoch != DRIFT_EPOCH_UNKNOWN:
            # The parent creates fresh metadata. A delayed session event must
            # never acquire a concurrent worker's newer executable identity.
            handle.metadata[_EXECUTABLE_KEY] = (
                self._executable_fingerprint() if drift_epoch in (None, self._drift.epoch) else None
            )
        return handle

    def _matches_executable(self, handle: RuntimeHandle | None) -> bool:
        # Explicit IDs and legacy handles retain the shared local drift policy.
        if handle is None or _EXECUTABLE_KEY not in handle.metadata:
            return True
        fingerprint = self._executable_fingerprint()
        return fingerprint is not None and handle.metadata[_EXECUTABLE_KEY] == fingerprint

    def _resolve_resume_session_id(self, current_handle: RuntimeHandle | None) -> str | None:
        if not self._matches_executable(current_handle):
            return None
        return super()._resolve_resume_session_id(current_handle)

    def _compose_prompt(
        self,
        prompt: str,
        system_prompt: str | None,
        tools: list[str] | None,
    ) -> str:
        """Use the same Vibe names in the model guidance and the CLI allowlist."""
        names = None if tools is None else [_TOOLS.get(name, name) for name in tools]
        return super()._compose_prompt(prompt, system_prompt, names)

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
        if runtime_handle is not None:
            resume_session_id = self._resolve_resume_session_id(runtime_handle)
        else:
            resume_session_id = self._drift.retire_resume(resume_session_id, None)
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
            if message.type == "assistant" and not message.tool_name and message.content.strip()
            else last_content
        )

    async def _maybe_dispatch_skill_intercept(
        self, prompt: str, current_handle: RuntimeHandle | None
    ) -> tuple[AgentMessage, ...] | None:
        messages = await super()._maybe_dispatch_skill_intercept(prompt, current_handle)
        if not messages or not messages[-1].is_final:
            return messages
        # Dispatch settled this turn locally. Only fallthrough starts a worker.
        return tuple(self._local_message(m) for m in messages)

    def _settled_skill_result(
        self, request: Resolved, handle: RuntimeHandle | None, messages: tuple[AgentMessage, ...]
    ) -> tuple[AgentMessage, ...] | None:
        # A dispatcher may omit both the tool call and the outgoing handle.
        if request.mcp_tool not in {"ouroboros_generate_seed", "ouroboros_interview"}:
            return None
        final = messages[-1]
        incoming = InterviewSessionTransition(request, handle)
        returned = InterviewSessionTransition(request, final.resume_handle)
        if final.is_final and (
            final.resume_handle is None
            or (request.mcp_tool == "ouroboros_interview" and not returned.session_id)
        ):
            metadata = final.data
            if incoming.session_id and not metadata.get("session_id"):
                metadata = {**metadata, "session_id": incoming.session_id}
            restored = (returned if final.resume_handle else incoming).resume_handle(
                metadata,
                backend=self.runtime_backend,
                cwd=self.working_directory,
                approval_mode=self.permission_mode,
            )
            final = replace(final, resume_handle=restored)
            messages = (*messages[:-1], final)

        if request.mcp_tool == "ouroboros_generate_seed":
            error = self._extract_recoverable_dispatch_error(messages)
            if error and error.data.get("error_type") == "MCPToolError":
                for key in ("meta", "mcp_meta"):
                    meta = error.data.get(key)
                    if isinstance(meta, Mapping) and meta.get("provider") == "deferred":
                        return messages
            return None
        if self._llm_backend != "deferred":
            error = self._extract_recoverable_dispatch_error(messages)
            if error is None:
                return messages
            for source in (
                error.data,
                error.data.get("mcp_args"),
                messages[0].data.get("tool_input"),
                self._build_tool_arguments(request, error.resume_handle),
            ):
                session_id = source.get("session_id") if isinstance(source, Mapping) else None
                if isinstance(session_id, str) and session_id.strip():
                    return messages
            return None

        if final.is_final and self._is_unscored_close(final):
            final = replace(
                final,
                content=(
                    "Ambiguity scoring requires a separate completion provider. "
                    "Set llm.backend and retry closing this interview.\n\n"
                    f"{final.content}"
                ),
                data={**final.data, "subtype": "error", "recoverable": True},
            )
            messages = (*messages[:-1], final)
        return messages

    @staticmethod
    def _is_unscored_close(result: AgentMessage) -> bool:
        # Both dispatchers expose authoring metadata at the top level. Only an
        # explicit null score at the completion gate signals a failed rescore.
        match result.data:
            case {
                "subtype": "success",
                "seed_ready": False,
                "ambiguity_score": None,
                "interview_reasoning": {
                    "phase": "completion_gate",
                    "answered_rounds": int(answered),
                },
            }:
                # An unanswered opening may still require an initial context summary.
                return answered > 0
        return False

    def _prelaunch_failure(self, message: AgentMessage) -> AgentMessage:
        return self._local_message(message)

    @staticmethod
    def _local_message(message: AgentMessage) -> AgentMessage:
        handle = message.resume_handle
        if handle is None:
            return message
        event = _TOOL_STARTED_RUNTIME_EVENT_TYPE
        if message.is_final:
            event = "run.failed" if message.is_error else "run.completed"
        # Preserve resume identity, but detach the previous process's live controls.
        local = replace(
            handle.bind_controls(),
            updated_at=datetime.now(UTC).isoformat(),
            metadata={**handle.metadata, "runtime_event_type": event},
        )
        return replace(message, resume_handle=local)

    def _bind_runtime_handle_controls(
        self, handle: RuntimeHandle | None, *, process: Any, control_state: dict[str, Any]
    ) -> RuntimeHandle | None:
        if not control_state.get("vibe_started"):
            control_state["vibe_started"] = True
            if handle is not None:
                # A reconstructed worker can change workspace and policy before it has an ID.
                handle = replace(handle, cwd=self._cwd, approval_mode=self._permission_mode)
            if handle is not None and handle.native_session_id:
                if self._resolve_resume_session_id(handle) is None:
                    # Force a fresh binding even if the new CLI reuses the ID.
                    handle = replace(handle, native_session_id=None)
                elif _EXECUTABLE_KEY not in handle.metadata:
                    # An explicit resume can keep the same ID throughout.
                    fingerprint = self._executable_fingerprint()
                    handle = replace(
                        handle, metadata={**handle.metadata, _EXECUTABLE_KEY: fingerprint}
                    )

        return super()._bind_runtime_handle_controls(
            handle, process=process, control_state=control_state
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
        text = self._assistant_text(event)
        if not text:
            return []
        return [AgentMessage(type="assistant", content=text, resume_handle=current_handle)]

    @staticmethod
    def _assistant_text(event: Mapping[str, Any]) -> str:
        if event.get("type") != "message" or event.get("role") != "assistant":
            return ""
        if event.get("generationStatus", "completed") != "completed":
            return ""
        parts = event.get("content")
        if not isinstance(parts, list):
            return ""
        return "".join(
            p["text"]
            for p in parts
            if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
        )[:MAX_LLM_RESPONSE_LENGTH]
