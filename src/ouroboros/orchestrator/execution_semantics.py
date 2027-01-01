"""Exact durable execution-semantics schema and legacy admission rules."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import NamedTuple

from ouroboros.config import MAX_USAGE_LIMIT_PAUSE_SECONDS, get_usage_limit_pause_seconds
from ouroboros.orchestrator.adapter import AgentRuntime
from ouroboros.orchestrator.adaptive_concurrency import adaptive_concurrency_policy
from ouroboros.orchestrator.backend_limits import plan_fan_out_concurrency, resolve_backend_limits
from ouroboros.orchestrator.execution_authority import (
    runtime_effect_capabilities_contract,
    valid_runtime_effect_capabilities_contract,
)

CURRENT_EXECUTION_SEMANTICS_VERSION = 10
PRE_INTEGRATION_EXECUTION_SEMANTICS_VERSION = 9
PRE_TRANSCRIPT_VERIFIER_EXECUTION_SEMANTICS_VERSION = 8
PRE_EXEC_SANDBOX_EXECUTION_SEMANTICS_VERSION = 7
PRE_VERIFY_SHELL_EXECUTION_SEMANTICS_VERSION = 4
PRE_ADAPTIVE_EXECUTION_SEMANTICS_VERSION = 3


class ExecutionSemanticsRejection(NamedTuple):
    """One fail-closed resume rejection for runner-owned error translation."""

    message: str
    details: dict[str, object]


_CURRENT_KEYS = frozenset(
    {
        "version",
        "run_verify_commands",
        "exec_sandbox_enabled",
        "verify_command_timeout_seconds",
        "verify_shell_identity",
        "ac_retry_attempts",
        "cross_harness_redispatch",
        "enable_decomposition",
        "decomposition_mode",
        "max_decomposition_depth",
        "max_parallel_workers",
        "effective_parallel_workers",
        "adaptive_concurrency_policy",
        "fat_harness_mode",
        "transcript_verifier",
        "enable_integration_ownership",
        "shadow_replay_enabled",
        "checkpoint_store_enabled",
        "session_signal_hub_enabled",
        "context_pack_enabled",
        "backend_limits_backend",
        "backend_max_concurrency",
        "backend_requests_per_minute",
        "backend_tokens_per_minute",
        "backend_self_governs_rate_limit",
        "usage_limit_pause_seconds",
        "runtime_effect_capabilities",
    }
)
_BOOLEAN_KEYS = (
    "enable_integration_ownership",
    "run_verify_commands",
    "exec_sandbox_enabled",
    "cross_harness_redispatch",
    "enable_decomposition",
    "fat_harness_mode",
    "shadow_replay_enabled",
    "checkpoint_store_enabled",
    "session_signal_hub_enabled",
    "context_pack_enabled",
    "backend_self_governs_rate_limit",
)


_TRANSCRIPT_VERIFIER_MODES = ("decide", "record")
_PRE_TRANSCRIPT_VERIFIER_MODE = "decide"
"""The mode of every run sealed before the setting existed: the verifier decided."""


def build_execution_semantics_contract(
    *,
    adapter: AgentRuntime,
    run_verify_commands: bool,
    exec_sandbox_enabled: bool,
    verify_command_timeout_seconds: int,
    verify_shell_identity: Mapping[str, str] | None,
    ac_retry_attempts: int,
    cross_harness_redispatch_enabled: bool,
    enable_decomposition: bool,
    decomposition_mode: str,
    max_decomposition_depth: int,
    max_parallel_workers: int,
    fat_harness_mode: bool,
    transcript_verifier: str,
    enable_integration_ownership: bool,
    shadow_replay_enabled: bool,
    checkpoint_store_enabled: bool,
    session_signal_hub_enabled: bool,
    context_pack_enabled: bool,
) -> dict[str, object]:
    """Snapshot the runner-owned scalar policy for durable execution."""
    backend_limits = resolve_backend_limits(adapter.runtime_backend)
    effective_parallel_workers = plan_fan_out_concurrency(
        max_parallel_workers,
        backend_limits,
    )
    return {
        "version": CURRENT_EXECUTION_SEMANTICS_VERSION,
        "run_verify_commands": run_verify_commands,
        "exec_sandbox_enabled": exec_sandbox_enabled,
        "verify_command_timeout_seconds": verify_command_timeout_seconds,
        "verify_shell_identity": (
            dict(verify_shell_identity) if verify_shell_identity is not None else None
        ),
        "ac_retry_attempts": ac_retry_attempts,
        "cross_harness_redispatch": cross_harness_redispatch_enabled,
        "enable_decomposition": enable_decomposition,
        "decomposition_mode": decomposition_mode,
        "max_decomposition_depth": max_decomposition_depth,
        "max_parallel_workers": max_parallel_workers,
        "effective_parallel_workers": effective_parallel_workers,
        "adaptive_concurrency_policy": adaptive_concurrency_policy(
            initial_limit=effective_parallel_workers,
            max_limit=max_parallel_workers,
        ),
        "fat_harness_mode": fat_harness_mode,
        "transcript_verifier": transcript_verifier,
        "enable_integration_ownership": enable_integration_ownership,
        "shadow_replay_enabled": shadow_replay_enabled,
        "checkpoint_store_enabled": checkpoint_store_enabled,
        "session_signal_hub_enabled": session_signal_hub_enabled,
        "context_pack_enabled": context_pack_enabled,
        "backend_limits_backend": backend_limits.backend,
        "backend_max_concurrency": backend_limits.max_concurrency,
        "backend_requests_per_minute": backend_limits.requests_per_minute,
        "backend_tokens_per_minute": backend_limits.tokens_per_minute,
        "backend_self_governs_rate_limit": bool(getattr(adapter, "self_governs_rate_limit", False)),
        "usage_limit_pause_seconds": get_usage_limit_pause_seconds(),
        "runtime_effect_capabilities": runtime_effect_capabilities_contract(adapter),
    }


def _has_exact_keys(value: object, expected: frozenset[str]) -> bool:
    """Inspect at most one key beyond the finite durable schema."""
    if not isinstance(value, Mapping):
        return False
    try:
        iterator = iter(value)
    except Exception:
        return False
    seen: set[str] = set()
    for index in range(len(expected) + 1):
        try:
            key = next(iterator)
        except StopIteration:
            return len(seen) == len(expected)
        except Exception:
            return False
        if index >= len(expected) or type(key) is not str or key not in expected or key in seen:
            return False
        seen.add(key)
    return False


def _valid_verify_shell_identity(value: object) -> bool:
    if value is None:
        return True
    if not isinstance(value, Mapping) or set(value) != {"path", "realpath", "sha256"}:
        return False
    path = value.get("path")
    realpath = value.get("realpath")
    digest = value.get("sha256")
    return bool(
        isinstance(path, str)
        and path
        and isinstance(realpath, str)
        and realpath
        and isinstance(digest, str)
        and len(digest) == 64
        and all(char in "0123456789abcdef" for char in digest)
    )


def valid_execution_semantics_contract(value: object) -> bool:
    """Validate the exact current scalar executor schema."""
    if not isinstance(value, Mapping) or not _has_exact_keys(value, _CURRENT_KEYS):
        return False
    if (
        type(value.get("version")) is not int
        or value.get("version") != CURRENT_EXECUTION_SEMANTICS_VERSION
        or any(type(value.get(key)) is not bool for key in _BOOLEAN_KEYS)
    ):
        return False
    timeout = value.get("verify_command_timeout_seconds")
    verify_shell_identity = value.get("verify_shell_identity")
    retries = value.get("ac_retry_attempts")
    max_depth = value.get("max_decomposition_depth")
    max_workers = value.get("max_parallel_workers")
    effective_workers = value.get("effective_parallel_workers")
    adaptive_policy = value.get("adaptive_concurrency_policy")
    mode = value.get("decomposition_mode")
    backend = value.get("backend_limits_backend")
    backend_max_concurrency = value.get("backend_max_concurrency")
    backend_limits = (
        backend_max_concurrency,
        value.get("backend_requests_per_minute"),
        value.get("backend_tokens_per_minute"),
    )
    usage_limit_pause_seconds = value.get("usage_limit_pause_seconds")
    expected_effective_workers = (
        min(max_workers, backend_max_concurrency)
        if type(max_workers) is int and type(backend_max_concurrency) is int
        else max_workers
    )
    return bool(
        value.get("transcript_verifier") in _TRANSCRIPT_VERIFIER_MODES
        and type(timeout) is int
        and timeout >= 1
        and _valid_verify_shell_identity(verify_shell_identity)
        and type(retries) is int
        and retries >= 0
        and type(max_depth) is int
        and max_depth >= 0
        and type(max_workers) is int
        and max_workers >= 1
        and type(effective_workers) is int
        and 1 <= effective_workers <= max_workers
        and effective_workers == expected_effective_workers
        and isinstance(adaptive_policy, Mapping)
        and dict(adaptive_policy)
        == adaptive_concurrency_policy(
            initial_limit=effective_workers,
            max_limit=max_workers,
        )
        and isinstance(mode, str)
        and mode in {"bounce_only", "off"}
        and (value.get("enable_decomposition") is True or mode == "off")
        and isinstance(backend, str)
        and bool(backend)
        and all(item is None or (type(item) is int and item >= 1) for item in backend_limits)
        and type(usage_limit_pause_seconds) is int
        and 1 <= usage_limit_pause_seconds <= MAX_USAGE_LIMIT_PAUSE_SECONDS
        and valid_runtime_effect_capabilities_contract(value.get("runtime_effect_capabilities"))
    )


def migrated_pre_verify_shell_execution_semantics(
    value: object,
) -> dict[str, object] | None:
    """Migrate v4/v5 shell authority to conservative unavailable verification.

    V4 had no shell authority; V5 sealed only a lexical path. Neither can prove
    the canonical executable that should judge pending criteria, so both resume
    with a durable ``None`` identity instead of selecting a new live target.
    """
    if (
        not isinstance(value, Mapping)
        or "verify_shell_identity" in value
        or "enable_integration_ownership" in value
    ):
        return None
    version = value.get("version")
    if version == 4:
        if "verify_shell_path" in value:
            return None
    elif version == 5:
        if "verify_shell_path" not in value:
            return None
    else:
        return None
    migrated = dict(value)
    migrated.pop("verify_shell_path", None)
    migrated["version"] = CURRENT_EXECUTION_SEMANTICS_VERSION
    migrated["enable_integration_ownership"] = False
    migrated["verify_shell_identity"] = None
    migrated["exec_sandbox_enabled"] = True
    migrated["transcript_verifier"] = _PRE_TRANSCRIPT_VERIFIER_MODE
    if valid_execution_semantics_contract(
        migrated
    ) or valid_legacy_preflight_execution_semantics_contract(migrated):
        return migrated
    return None


def migrated_pre_exec_sandbox_execution_semantics(
    value: object,
) -> dict[str, object] | None:
    """Migrate the exact v7 shape, which predates the execution sandbox policy.

    A v7 run never recorded a sandbox choice, so it resumes with the confined
    policy (``True``); a controller whose sandbox is switched off then sees
    drift and refuses the resume instead of silently running unconfined.
    """
    if (
        not isinstance(value, Mapping)
        or value.get("version") != PRE_EXEC_SANDBOX_EXECUTION_SEMANTICS_VERSION
        or "exec_sandbox_enabled" in value
        or "enable_integration_ownership" in value
    ):
        return None
    migrated = dict(value)
    migrated["version"] = CURRENT_EXECUTION_SEMANTICS_VERSION
    migrated["enable_integration_ownership"] = False
    migrated["exec_sandbox_enabled"] = True
    migrated["transcript_verifier"] = _PRE_TRANSCRIPT_VERIFIER_MODE
    if valid_execution_semantics_contract(
        migrated
    ) or valid_legacy_preflight_execution_semantics_contract(migrated):
        return migrated
    return None


def migrated_pre_transcript_verifier_execution_semantics(
    value: object,
) -> dict[str, object] | None:
    """Migrate the exact v8 shape, which predates the transcript verifier mode.

    A v8 run's verifier decided, so it resumes with ``decide``, whatever
    ``execution.transcript_verifier`` says now: the runner takes the sealed
    mode on resume, so the run's remaining criteria are accepted as its
    earlier ones were.
    """
    if (
        not isinstance(value, Mapping)
        or value.get("version") != PRE_TRANSCRIPT_VERIFIER_EXECUTION_SEMANTICS_VERSION
        or "transcript_verifier" in value
        or "enable_integration_ownership" in value
    ):
        return None
    migrated = dict(value)
    migrated["version"] = CURRENT_EXECUTION_SEMANTICS_VERSION
    migrated["enable_integration_ownership"] = False
    migrated["transcript_verifier"] = _PRE_TRANSCRIPT_VERIFIER_MODE
    if valid_execution_semantics_contract(
        migrated
    ) or valid_legacy_preflight_execution_semantics_contract(migrated):
        return migrated
    return None


def migrated_pre_integration_execution_semantics(value: object) -> dict[str, object] | None:
    """Keep sealed v9 runs on their original provider-call and acceptance contract."""
    if (
        not isinstance(value, Mapping)
        or type(value.get("version")) is not int
        or value.get("version") != PRE_INTEGRATION_EXECUTION_SEMANTICS_VERSION
        or "enable_integration_ownership" in value
    ):
        return None
    migrated = dict(value)
    migrated["version"] = CURRENT_EXECUTION_SEMANTICS_VERSION
    migrated["enable_integration_ownership"] = False
    if valid_execution_semantics_contract(
        migrated
    ) or valid_legacy_preflight_execution_semantics_contract(migrated):
        return migrated
    return None


def valid_legacy_preflight_execution_semantics_contract(value: object) -> bool:
    """Recognize only the retired current-schema preflight snapshot."""
    if (
        not isinstance(value, Mapping)
        or value.get("decomposition_mode") != "preflight"
        or value.get("enable_decomposition") is not True
    ):
        return False
    migrated = dict(value)
    migrated["decomposition_mode"] = "bounce_only"
    return valid_execution_semantics_contract(migrated)


def pre_adaptive_execution_semantics_rejection(
    value: object,
    persisted_fingerprint: object,
    *,
    fingerprint: Callable[[Mapping[str, object]], str],
) -> ExecutionSemanticsRejection | None:
    """Describe rejection of the exact v3 shape whose static limit changed meaning."""
    if (
        not isinstance(value, Mapping)
        or value.get("version") != PRE_ADAPTIVE_EXECUTION_SEMANTICS_VERSION
        or "adaptive_concurrency_policy" in value
    ):
        return None
    initial_limit = value.get("effective_parallel_workers")
    max_limit = value.get("max_parallel_workers")
    if type(initial_limit) is not int or type(max_limit) is not int:
        return None
    candidate = dict(value)
    candidate["version"] = CURRENT_EXECUTION_SEMANTICS_VERSION
    candidate["adaptive_concurrency_policy"] = adaptive_concurrency_policy(
        initial_limit=initial_limit,
        max_limit=max_limit,
    )
    candidate["verify_shell_identity"] = None
    candidate["exec_sandbox_enabled"] = True
    candidate["transcript_verifier"] = _PRE_TRANSCRIPT_VERIFIER_MODE
    candidate["enable_integration_ownership"] = False
    if not valid_execution_semantics_contract(candidate):
        return None
    if not isinstance(persisted_fingerprint, str) or persisted_fingerprint != fingerprint(
        dict(value)
    ):
        return ExecutionSemanticsRejection(
            "Cannot resume with an invalid pre-adaptive execution contract",
            {"invalid": "execution_semantics_fingerprint"},
        )
    return ExecutionSemanticsRejection(
        "Cannot resume a pre-adaptive execution-semantics contract",
        {
            "execution_semantics_version": PRE_ADAPTIVE_EXECUTION_SEMANTICS_VERSION,
            "resume_blocked": "adaptive_concurrency_policy_unavailable",
            "retryable": False,
            "hint": "Start a new session under the durable adaptive policy.",
        },
    )


__all__ = [
    "CURRENT_EXECUTION_SEMANTICS_VERSION",
    "build_execution_semantics_contract",
    "migrated_pre_integration_execution_semantics",
    "ExecutionSemanticsRejection",
    "migrated_pre_exec_sandbox_execution_semantics",
    "migrated_pre_transcript_verifier_execution_semantics",
    "migrated_pre_verify_shell_execution_semantics",
    "pre_adaptive_execution_semantics_rejection",
    "valid_execution_semantics_contract",
    "valid_legacy_preflight_execution_semantics_contract",
]
