# Grok Bot public-surface verification record

Date: 2026-11-28 (Asia/Seoul)

## Official sources checked

| Source | Confirmed fact used by the implementation |
| --- | --- |
| [Use the computer and apps](https://docs.x.ai/grok-bot/computer-and-apps) | Persistent cloud computer; command line/filesystem; custom MCP server by URL or command; shared Bot account computer |
| [Connectors](https://docs.x.ai/grok/connectors) | Custom MCP connector; server URL and authentication; public reachability/tunneling requirement |
| [Connector Management](https://docs.x.ai/grok/connector-management) | Business/Enterprise admin provisioning and custom MCP URL flow |
| [Grok Bot FAQ](https://docs.x.ai/grok-bot/faq) | Cloud execution versus user-approved desktop execution; shared files/logins; background work |
| [xAI Tool Usage Details](https://docs.x.ai/developers/tools/tool-usage-details) | xAI API server-side MCP tool calls are a separate API surface, not evidence of a Grok Bot callback API |

The docs support treating MCP as the public boundary. They do not document an
external request/callback API for sending a message to a named personal Bot
from this repository. That absence is recorded as an unverified condition,
not converted into an assumption.

## Repository evidence

The existing implementation was inspected before adding the adapter:

- `src/ouroboros/orchestrator/grok_cli_runtime.py` is the Grok Build CLI
  subprocess runtime (`grok -p`, streaming JSON, permission flags). It remains
  untouched and is not used by the personal-agent adapter.
- `src/ouroboros/orchestrator/runtime_factory.py` already selects the generic
  `host` backend.
- `src/ouroboros/orchestrator/host_dispatch.py` already provides durable
  fan-out correlation, one-shot dispatch announcements, deadlines, stale
  dispatch poisoning, and the server-side verification seam.
- `docs/runtime-guides/host.md` documents the existing
  `start_execute_seed → job_wait → submit_fanout_results → verification`
  lifecycle and its Evolve/Ralph limitation.
- `src/ouroboros/mcp/host_context.py` intentionally keeps host identity and
  capability negotiation generic. The new adapter does not invent a Grok
  client identity in that core module.

Relevant history was checked with:

```bash
git log --all --oneline -- src/ouroboros/orchestrator/grok_cli_runtime.py
git log --all --oneline -- src/ouroboros/orchestrator/host_dispatch.py
git log --all --oneline -- ':(glob)**/*openclaw*'
git log --all --oneline -S'ChatGPT Host' -- .
git log --all --oneline -S'chatgpt' -- .
```

The Grok CLI runtime was introduced by `9461dc5d`; host-driven execution by
`419df835`. The historical OpenClaw channel scaffold (`312aa16`) was removed
by `94d1e1fa` after the architecture moved toward native MCP/skill routing.
The ChatGPT search produced no matching current/history record in this
checkout, so no removed private bridge was reconstructed.

## Live-access result

No authenticated Grok Bot surface was available for a safe read-only or
end-to-end test. The available computer-use inventory contained no Grok Bot
application or authenticated Grok tab; only Codex MCP Apps and the in-app
browser were present. No connector was added, no message was sent, and no
credential or external process was started on the user's behalf.

## Implemented proof instead

The fake host transport in
`tests/integration/host/test_personal_agent_host.py` exercises the public
contract end to end: ordinary-message rejection, explicit `start_auto`, job
polling, pending dispatch extraction, correlated result submission, terminal
Seed/execution/evaluation/verification evidence, resume identity, and a
host-worker failure/recovery path. It is intentionally not labeled as a live
Grok test.
