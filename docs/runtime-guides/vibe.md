# Mistral Vibe Desktop and CLI

Use **Desktop** to work on a validated Seed in a local Code conversation.
Use **CLI** to have the Ouroboros orchestrator run Vibe workers and track
their results. Both paths need an Ouroboros build containing this integration.
From this checkout, install with `uv tool install .` or prefix the examples
with `uv run` while working in the Ouroboros repository.

## Desktop · local Code session

1. Install [Vibe Desktop](https://docs.mistral.ai/vibe/code/desktop), sign in,
   choose **Code** and start a local session in your repository. Desktop has
   its own engine. You can use this path without installing Vibe CLI or
   configuring a separate completion provider.
2. In the selected conversation open **+ → Terminal** as described in
   [Follow and inspect work](https://docs.mistral.ai/vibe/code/desktop/follow-work).
   Check the current folder, especially when using a worktree. From the
   intended project root, run the following with a trusted Ouroboros Seed.

   ```sh
   ouroboros run vibe-desktop seed.yaml
   ```

3. Check the printed workspace, Seed ID, goal, constraints and criteria.
   Review this text for sensitive data before sharing it. Paste the complete
   output into that conversation, or ask the local agent to run the command
   and carry out the returned task. Review proposed actions and the diff,
   and rerun the reported checks in the same terminal.

The command validates the Seed and prints the worker instructions. It stops
on an invalid Seed or a project target different from the terminal directory.
Open the correct checkout if that happens. The app performs the work after
you send the task. This handoff creates no orchestrator job, verification
verdict or resume checkpoint. It does not configure Work or cloud sessions.
For automatic orchestration from Desktop, use the CLI path in its terminal.

## CLI · orchestrated execution

Install [Vibe Code CLI](https://docs.mistral.ai/vibe/code/cli/work-with-cli)
and configure a provider in Vibe. The adapter was exercised with
`mistral-vibe` 3.2.10. Check that your version supports streaming messages,
stdin prompts, approval policies and session IDs.

```sh
uv tool install mistral-vibe
vibe --version
vibe --help
vibe
```

Finish Vibe setup, try a short prompt, then exit. Configure the runtime
and validate the Seed before executing it in a trusted checkout.

```sh
ouroboros setup --runtime vibe --llm-backend deferred --non-interactive
ouroboros run workflow seed.yaml --dry-run
ouroboros run workflow seed.yaml --runtime vibe --orchestrator
```

**Review permissions first.** Runner-driven execution can request
`bypassPermissions`, which requests Vibe's `auto-approve` policy. This can
run shell commands and change files without prompting. Direct adapter calls
default to `acceptEdits` (`accept-edits`), and explicit `default` maps to
`ask`. Unattended calls requiring approval are denied. Administrator policies
still apply. See [Mistral permissions](https://docs.mistral.ai/vibe/code/safety-approvals-permissions).
Tool lists translate to `--enabled-tools` or `--disabled-tools '*'` for
an empty list. Treat these as advisory. In 3.2.10 some built-ins remained
visible to a local provider even with the disable flag.

- If discovery fails, set `OUROBOROS_VIBE_CLI_PATH` to the executable or set
  `orchestrator.vibe_cli_path` in `~/.ouroboros/config.yaml`. Executable
  overrides take precedence over saved paths, followed by PATH. Desktop
  installation alone does not provide this executable.
- Vibe handles worker authentication and model selection. The default omits
  `--model`. A specific model must be a configured Vibe alias. The runtime
  sends prompts on stdin with `-p --output streaming`, reports tool effects
  and assistant text, and uses `--resume` with the captured session ID.
  A resumed session retains its model.
- Vibe is an execution backend. For interviews, Seed generation and semantic
  evaluation, replace `deferred` with a configured completion backend such
  as `codex`. Omit `--llm-backend` in non-interactive setup to keep an
  existing selection. Each provider may incur charges.

## Optional CLI chat tools

To use Ouroboros tools from interactive Vibe, install the MCP extra
(`uv tool install --force '.[mcp]'` from this checkout), then register
the local server with [Vibe MCP](https://docs.mistral.ai/vibe/code/cli/mcp-servers).

```sh
vibe mcp add ouroboros --transport stdio --command ouroboros --arg mcp --arg serve
```

Start a new CLI session, check `/mcp`, and ask Vibe to use
`ouroboros_session_status` for an existing session. The server inherits
your Ouroboros configuration. Use an absolute executable path if PATH
differs. Remove the registration with `vibe mcp remove ouroboros`.
