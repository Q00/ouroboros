"""Keep MCP composition available without starting a completion provider."""

from ouroboros.core.errors import ProviderError
from ouroboros.core.types import Result
from ouroboros.providers.base import CompletionConfig, CompletionResponse, Message


class DeferredCompletion:
    """Fail locally when a completion is requested, never during runtime construction."""

    async def complete(
        self, messages: list[Message], config: CompletionConfig
    ) -> Result[CompletionResponse, ProviderError]:
        stage = (
            config.role
            or "This completion step (interview, seed generation, evaluation or reflection)"
        )
        return Result.err(
            ProviderError(
                f"{stage} requires a separate completion provider. "
                "Set llm.backend in ~/.ouroboros/config.yaml (for example codex or gemini) "
                "or set OUROBOROS_LLM_BACKEND and restart the MCP server.",
                provider="deferred",
            )
        )
