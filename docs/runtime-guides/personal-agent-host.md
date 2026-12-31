# Personal-agent host adapter

This guide describes the optional host contract for a personal agent such as
Grok Bot. It is a host-facing access layer over Ouroboros's existing MCP
tools; it is not another agent runtime and it does not replace the local Grok
Build CLI runtime.

The implementation is in
[`ouroboros.integrations.personal_agent_host`](../../src/ouroboros/integrations/personal_agent_host.py).
It is deliberately platform-neutral so another personal agent or a cloud host
can implement the same contract without importing a private platform SDK.

## Boundary and explicit invocation

The adapter claims only messages that begin with an exact explicit prefix:

```text
/ouroboros <complex goal>
ooo auto <complex goal>
```

To resume a persisted Auto session:

```text
/ouroboros resume <auto_session_id>
ooo auto --resume <auto_session_id>
```

Every other message returns `None` from `start()` and causes no MCP call.
Consequently ordinary conversation, memory, search, mail, calendar, booking,
and scheduled work do not enter Ouroboros automatically. The host must also
keep the adapter behind its own explicit user-command or skill boundary.

## What is reused

An explicit request follows the existing job-tracked path:

```text
personal-agent message
  -> ouroboros_start_auto
     -> interview / intent refinement / Seed generation
     -> existing execution and server-side evaluation/verification
  -> ouroboros_job_wait
     -> pending_host_dispatches (when runtime=host)
  -> host runs the supplied worker prompt in the supplied workspace
  -> ouroboros_submit_fanout_results
  -> ouroboros_job_wait / ouroboros_job_result
```

The minimum negotiated tool set is:

| Tool | Responsibility |
| --- | --- |
| `ouroboros_start_auto` | Create or resume the durable Auto session and job |
| `ouroboros_job_wait` | Poll state and receive one-shot host dispatch announcements |
| `ouroboros_submit_fanout_results` | Return the worker result through the existing correlation and validation guards |
| `ouroboros_job_result` | Fetch the terminal result and verification evidence |

`PersonalAgentHostAdapter.negotiate()` checks this set before a host claims
support. `MCPToolTransport` accepts either an Ouroboros MCP adapter, an MCP SDK
client wrapper, or an async callable, so the optional integration does not add
an MCP SDK dependency to the base package.

## Host-side lifecycle

The smallest host implementation is equivalent to:

```python
from ouroboros.integrations import (
    GrokBotHostAdapter,
    JsonHostReceiptStore,
    MCPToolTransport,
)

adapter = GrokBotHostAdapter(
    MCPToolTransport(mcp_client),
    receipt_store=JsonHostReceiptStore(".ouroboros/host-receipts"),
)
receipt = await adapter.start(
    message,
    host_session_id=host_conversation_id,
    cwd=host_workspace,
)
if receipt is not None:
    while not receipt.is_terminal:
        receipt = await adapter.wait(receipt)
        for dispatch in receipt.pending_host_dispatches:
            # The host's native worker/subagent executes this exact prompt in
            # dispatch.working_directory, then returns its final output.
            worker_output = await run_native_worker(
                dispatch.prompt,
                cwd=dispatch.working_directory,
            )
            receipt = await adapter.submit_dispatch(receipt, dispatch, worker_output)
    receipt = await adapter.result(receipt)
    show_to_user(receipt.to_dict())
```

The example is an adapter contract, not a new local CLI or a claim about a
Grok Bot extension API. A host that cannot spawn a worker must submit
`undispatched=True`; it must not invent output. A stale, malformed, or
correlation-mismatched dispatch is rejected and must not be replayed.

The receipt records the host name, request ID, host session ID, Auto session ID,
job ID, cursor, current state, pending dispatch identity, Seed, execution,
evaluation, verification, failure, recovery, and a resume call. Unknown server
fields remain in `state` for forward compatibility. `JsonHostReceiptStore`
atomically stores the receipt after every lifecycle response, so a restarted
adapter reloads the latest cursor and pending dispatches instead of starting a
second Auto session for the same explicit request. Use a stable
`host_session_id` for each conversation; without one, identical requests share
the deterministic fallback key.

## Runtime and execution location

For this adapter the MCP server must select the existing host-driven runtime:

```bash
export OUROBOROS_MCP_AUTH_TOKEN='set-this-outside-the-repository'
ouroboros mcp serve --runtime host \
  --transport streamable-http \
  --host 0.0.0.0 \
  --port 8080 \
  --allowed-host ouroboros.example.com \
  --allow-remote \
  --workspace-root /path/to/allowed/workspace
```

Use a secret manager or environment injection for the token; never put a real
token in a seed, source file, shell transcript, or Git commit. Restrict
`--workspace-root` to the smallest allowed project tree. The network MCP
server's authenticated process owns the live host-dispatch waiter. The worker
must be able to access the exact `working_directory` returned in
`pending_host_dispatches`; an HTTP connection alone does not synchronize two
unrelated filesystems.

The existing host runtime intentionally rejects direct terminal
`ouroboros run`, direct `ouroboros_execute_seed`, and Evolve/Ralph jobs that do
not carry a session scope. Use the job-tracked MCP path above. A host that needs
Ralph/evolution must select an executable runtime for that stage until the
existing session-scope limitation is removed.

## Recovery and failure handling

- Configure `JsonHostReceiptStore` and let the adapter persist
  `auto_session_id`, `job_id`, the latest monotonic `cursor`, and pending
  dispatches after every response.
- Resume with `ouroboros_start_auto` and `{"resume": "<auto_session_id>"}`;
  do not start a new goal when recovering an existing session.
- Poll `ouroboros_job_wait` after a transport or host restart. Persisted Auto
  and fan-out records survive, but the in-process live waiter belongs to the
  serving MCP process.
- A lost or expired dispatch results in a fresh dispatch ID on retry. Never
  replay a prior `dispatch_id` after it is reported stale.
- Preserve terminal `failure` and `recovery` fields and show verification
  evidence from the receipt. A worker failure is not a successful empty result.

## Grok Bot deployment status

The official Grok Bot documentation currently describes a persistent cloud
computer with command line/filesystem access and a custom MCP connector that
discovers tools from a reachable server. It also documents a command-based
custom connector. Those public surfaces make the MCP contract a plausible
integration boundary, but this repository does not assume an undocumented Bot
callback, private message API, or hidden filesystem mount.

See [the Grok Bot-specific evidence and setup notes](grok-bot.md) and the
[public-surface verification record](../verification/grok-bot-public-surface.md)
for the exact confirmed and unconfirmed conditions.
