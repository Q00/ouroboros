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
]
