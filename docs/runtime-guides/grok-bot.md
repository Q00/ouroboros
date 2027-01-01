# Grok Bot host (public MCP contract)

This is separate from the [Grok Build CLI runtime](grok.md). The CLI runtime
starts a local `grok -p` subprocess and is selected with `--runtime grok`.
Grok Bot is a personal-agent host: it may call a public MCP connector and may
run work on its own cloud computer. For the latter, Ouroboros uses
`--runtime host` and the reusable
[personal-agent host adapter](personal-agent-host.md).

## Confirmed public surface

As checked on 2026-11-28, the official documentation says:

- Bots use a persistent cloud computer with a browser, command line, and
  filesystem; files, sign-ins, and command-line credentials are shared by Bots
  on the account. See [Use the computer and apps](https://docs.x.ai/grok-bot/computer-and-apps).
- A custom MCP server can be added by URL or by a command that runs on the Bot
  computer. The desktop connector UI supports Remote HTTPS and Command types.
  See the same [computer and apps guide](https://docs.x.ai/grok-bot/computer-and-apps).
- A custom MCP connector can be entered at `grok.com/connectors`; the official
  connector guide says the server URL must be reachable over the public
  internet and may require tunneling and authentication. See
  [Connectors](https://docs.x.ai/grok/connectors).
- Business/Enterprise teams may require an administrator to provision the
  connector. See [Connector Management](https://docs.x.ai/grok/connector-management).
- Desktop command execution is user-controlled and normally asks for approval;
  Grok Bot's own work runs on its cloud computer. See [the FAQ](https://docs.x.ai/grok-bot/faq).

These facts are enough to define a public-MCP integration boundary. They do
not define a stable external API that lets this repository submit a message to
a particular user's Bot or receive a Bot callback. No such private API is
implemented or implied here.

## Candidate deployment shapes

### Remote HTTPS custom connector

Run `ouroboros mcp serve --runtime host --transport streamable-http` behind an
authenticated HTTPS endpoint and register that endpoint as a custom MCP
connector. The endpoint and its workspace must be designed so the worker path
returned by Ouroboros is accessible to the host. A local-only URL is not
enough for the cloud Bot; follow the official tunneling and authentication
requirements.

### Command custom connector

The official UI documents a command connector that runs on the Bot computer.
That could co-locate the MCP server and its workspace, but the exact command
environment, Python/`uv` availability, long-running process behavior, auth
headers, and lifecycle semantics were not available for an unauthenticated
end-to-end test. Treat this as an operator experiment, not a repository
guarantee. The adapter does not install or wrap a `grok` executable.

## Explicit user flow

Configure the host-side skill or instruction to call the adapter only for a
message beginning with `/ouroboros` (or the documented `ooo auto` alias). The
adapter then calls `ouroboros_start_auto`; it does not inspect or intercept
ordinary Bot messages. The host must pump `ouroboros_job_wait`, execute each
announced worker using its native capability, submit the result, and return the
receipt's Seed/execution/evaluation/verification evidence to the user.

The fake-host integration test proves this complete contract without claiming
that it is a live Grok Bot connection:

```bash
uv run pytest -q tests/unit/integrations/test_personal_agent_host.py \
  tests/integration/host/test_personal_agent_host.py
```

## Not verified

No authenticated Grok Bot account, connector, or public callback endpoint was
available in the development session. The computer/browser inventory exposed
only the Codex MCP Apps and in-app browser surfaces, so no live Bot message or
connector mutation was attempted. The repository therefore reports this
adapter as a tested public-contract/fake-host path, not as a completed
platform E2E connection.
