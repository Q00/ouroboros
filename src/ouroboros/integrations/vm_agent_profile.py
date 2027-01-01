"""Profiles for personal agents that provide a VM and a public tool surface."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True, slots=True)
class VMPersonalAgentProfile:
    """Description of a VM-backed personal-agent integration.

    A profile describes an integration boundary.  It does not contain a
    provider client or imply that a live account has been connected.
    """

    profile_name: str = "vm_personal_agent"
    host_name: str = "personal_agent"
    vm_root: str = "/workspace"
    transport_modes: tuple[str, ...] = ("command", "mcp")
    invocation_prefixes: tuple[str, ...] = ("/ouroboros", "ooo auto")
    public_surface: str = "vm_shell_or_custom_mcp"
    live_account_verified: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Return a serializable capability profile."""
        return {
            "profile_name": self.profile_name,
            "host_name": self.host_name,
            "vm_root": self.vm_root,
            "transport_modes": list(self.transport_modes),
            "invocation_prefixes": list(self.invocation_prefixes),
            "public_surface": self.public_surface,
            "live_account_verified": self.live_account_verified,
        }

    def create_runtime(
        self,
        transport: Any,
        *,
        host_workspace: str | Path,
        receipt_store: Any = None,
        default_timeout_seconds: float = 300.0,
    ) -> Any:
        """Build the reusable VM runtime for this profile.

        The import stays local so importing a profile never imports optional
        transport implementations or creates a filesystem state directory.
        """
        from ouroboros.integrations.vm_agent_runtime import (
            VMPersonalAgentRuntime,
            VMWorkspaceMapper,
        )

        return VMPersonalAgentRuntime(
            transport,
            workspace=VMWorkspaceMapper(host_workspace, self.vm_root),
            receipt_store=receipt_store,
            default_timeout_seconds=default_timeout_seconds,
        )


@dataclass(frozen=True, slots=True)
class GrokBotVMProfile(VMPersonalAgentProfile):
    """Public-surface profile for a Grok Bot cloud-computer VM.

    The profile intentionally describes the documented VM shell/custom MCP
    boundary.  It does not claim a private Grok Bot callback API or a paid
    account connection.
    """

    profile_name: str = "grok_bot_vm"
    host_name: str = "grok_bot"
    vm_root: str = "/workspace"
    transport_modes: tuple[str, ...] = ("command", "mcp")
    invocation_prefixes: tuple[str, ...] = ("/ouroboros", "ooo auto")
    public_surface: str = "grok_bot_cloud_computer_shell_or_custom_mcp"
    live_account_verified: bool = False


GROK_BOT_VM_PROFILE = GrokBotVMProfile()

__all__ = [
    "GROK_BOT_VM_PROFILE",
    "GrokBotVMProfile",
    "VMPersonalAgentProfile",
]
