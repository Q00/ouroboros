"""Optional integrations that sit outside the Ouroboros execution core.

Integrations in this package adapt a host's public tool surface to existing
Ouroboros contracts.  They must not make a platform SDK or a private host API
an installation-time dependency.
"""

from ouroboros.integrations.personal_agent_host import (
    GROK_BOT_HOST_NAME,
    HOST_ADAPTER_PROTOCOL,
    REQUIRED_HOST_TOOLS,
    GrokBotHostAdapter,
    HostAdapterError,
    HostCapabilityNegotiation,
    HostExecutionReceipt,
    HostInvocation,
    HostSubmissionError,
    HostToolResponse,
    HostToolTransport,
    MCPToolTransport,
    PendingHostDispatch,
    PersonalAgentHostAdapter,
    normalize_tool_response,
    parse_explicit_invocation,
)
from ouroboros.integrations.vm_agent_profile import (
    GROK_BOT_VM_PROFILE,
    GrokBotVMProfile,
    VMPersonalAgentProfile,
)
from ouroboros.integrations.vm_agent_runtime import (
    CommandVMTransport,
    JsonVMReceiptStore,
    MCPVMTransport,
    MemoryVMReceiptStore,
    VMArtifact,
    VMCommandTransport,
    VMExecutionReceipt,
    VMExecutionRequest,
    VMMCPTransport,
    VMPathError,
    VMPersonalAgentRuntime,
    VMRuntimeError,
    VMTransportDisconnected,
    VMTransportError,
    VMWorkspaceMapper,
)

__all__ = [
    "GROK_BOT_HOST_NAME",
    "HOST_ADAPTER_PROTOCOL",
    "REQUIRED_HOST_TOOLS",
    "GrokBotHostAdapter",
    "HostAdapterError",
    "HostCapabilityNegotiation",
    "HostExecutionReceipt",
    "HostInvocation",
    "HostSubmissionError",
    "HostToolResponse",
    "HostToolTransport",
    "MCPToolTransport",
    "PendingHostDispatch",
    "PersonalAgentHostAdapter",
    "normalize_tool_response",
    "parse_explicit_invocation",
    "GROK_BOT_VM_PROFILE",
    "GrokBotVMProfile",
    "VMPersonalAgentProfile",
    "CommandVMTransport",
    "JsonVMReceiptStore",
    "MCPVMTransport",
    "MemoryVMReceiptStore",
    "VMArtifact",
    "VMCommandTransport",
    "VMExecutionReceipt",
    "VMExecutionRequest",
    "VMMCPTransport",
    "VMPersonalAgentRuntime",
    "VMPathError",
    "VMRuntimeError",
    "VMTransportDisconnected",
    "VMTransportError",
    "VMWorkspaceMapper",
]
