# Mistral Vibe Desktop and CLI

Use **Desktop** to work on a validated Seed in a local Code conversation.
Use **CLI** to have the Ouroboros orchestrator run Vibe workers and track
their results. Both paths need an Ouroboros build containing this integration.
From this checkout, install with `uv tool install .` or prefix the examples
with `uv run` while working in the Ouroboros repository.

## Desktop · local Code session

1. Install [Vibe Desktop](https://docs.mistral.ai/vibe/code/desktop), sign in,
   choose **Code** and start a local session in your repository. Desktop shares
   the core agent engine with CLI. You can use this path without installing Vibe CLI or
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

## Capability and regression map

Checked 2027-01-01 KST against Mistral's [Desktop session model](https://docs.mistral.ai/vibe/code/desktop),
[local terminal](https://docs.mistral.ai/vibe/code/desktop/follow-work),
[programmatic CLI](https://docs.mistral.ai/vibe/code/cli/work-with-cli)
and the installed CLI 3.2.10 help. Compare the
[runtime matrix](../runtime-capability-matrix.md), especially Codex CLI
(the shared worker lifecycle) and Grok Build (execution-only selection).
Test names below are in `tests/unit/test_vibe.py` unless indicated.

| Reference behavior | Desktop local Code | CLI worker | Regression evidence |
| --- | --- | --- | --- |
| Codex Seed input and preview | Validate the Seed and project root, print only worker fields. The user controls submission. | Accept the workflow runtime selector and preview without launching a child. | `test_desktop_local_seed`, `test_desktop_rejects_invalid_or_wrong_workspace`, `test_cli_workflow_dry_run` |
| Grok-style runtime setup and health | No executable selection. Desktop runs the command in the chosen local terminal and does not embed the CLI. | Save runtime and preserve independent completion settings. Resolve executable override, saved path and PATH. | `test_setup`, `test_health_follows_executable_precedence`, `test_saved_cli_fallback_and_catalog`, Vibe cases in `tests/unit/test_runtime_setup_credentials_boundary.py` |
| Codex system instructions, model and tool policy | The user selects the conversation and reviews actions in the app. Terminal output cannot set app policies. | Compose instructions on stdin. Translate approval and advisory tool flags. Use configured aliases without live model discovery. | `test_cli_policies_and_model`, `test_cli_resume_handle_and_system_prompt` |
| Codex streamed answers, tool evidence and errors | Inspect changes in the conversation. The terminal handoff returns no agent event stream. | Convert completed messages and paired tool events. Require an answer and successful exit. | `test_cli_subprocess`, `test_shell_evidence`, `test_no_assistant_answer_is_failure` |
| Codex targeted resume and skill dispatch | Reopen the conversation in Desktop. No worker handle or skill router is attached to printed text. | Capture session ID and resume by handle. Route packaged skills before spawning Vibe. | `test_cli_resume_handle_and_system_prompt`, `test_cli_packaged_skill` |

The Desktop command in `cli/commands/run.py` ends before execution, so it
cannot populate the orchestrator's acceptance tree, event store, checkpoints
or dashboard. The CLI adapter in `orchestrator/vibe_cli_runtime.py` feeds
the shared runner. Evaluation, exit conditions and dashboard updates are
runner responsibilities. The adapter tests do not demonstrate a complete
evaluated workflow. Neither path supplies a standalone completion API for
interviews. The optional MCP registration above applies to CLI chat only.
