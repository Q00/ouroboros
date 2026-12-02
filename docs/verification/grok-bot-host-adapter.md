# Grok Bot host adapter verification log

Date: 2026-11-29 (Asia/Seoul)

This record covers the reusable personal-agent host contract implemented in
`ouroboros.integrations.personal_agent_host`. It deliberately distinguishes
the fake-host proof from a live Grok Bot connection.

## Automated checks

| Command | Result |
| --- | --- |
| `uv run ruff format src/ tests/` | Pass; 1,945 files unchanged |
| `uv run ruff check src/ tests/ --fix` | Pass |
| `uv run mypy src/ouroboros` | Pass; 816 source files |
| `uv run pytest -q tests/unit/integrations/test_personal_agent_host.py tests/integration/host/test_personal_agent_host.py` | Pass; 18 tests |
| `uv run --group mcp-test pytest -q tests/unit/docs/test_repo_paths.py::test_maintained_docs_name_only_existing_repository_paths tests/unit/test_dependencies_configured.py::test_mcp_serve_documentation_names_runtime_and_public_claude_aliases tests/unit/integrations/test_personal_agent_host.py tests/integration/host/test_personal_agent_host.py` | Pass; 20 tests |

The fake-host integration covers ordinary-message rejection, explicit start,
resume, job polling, one-shot host dispatch, correlated result submission,
terminal Seed/execution/evaluation/verification evidence, and an
undispatched-worker failure with recovery metadata.

## Existing-suite result

The first plain `uv run pytest` attempt stopped during collection because the
environment did not have the repository's optional `mcp` package. The suite
was then run with its declared test group:

```text
uv run --group mcp-test pytest -n 4 --dist loadgroup
```

That run collected 39,083 tests and produced 38,126 passed, 954 skipped, 1
expected failure, and 10 failures in 15:52. Two failures were documentation
contracts caused by the new guide and historical-path command; both were
fixed and the 20-test post-fix command above passed. The remaining eight
failures are outside this change and reproduce in a serial, targeted run:

- two Python 3.14 cancellation/shielded-future assertions in
  `tests/unit/boundary/test_base_regression.py`;
- two SQLite VM-step thresholds in
  `tests/unit/dashboard_web/test_reader_readonly_uri.py`;
- the real Ralph chaining test waiting on an external Claude CLI/provider;
- two Copilot Anthropic model-id mapping assertions;
- the `PYTHONPLATLIBDIR` poison expectation in the skill-artifact test.

No source or test files for those existing areas were changed.

## Live platform check

No authenticated Grok Bot account, connector, or Bot callback surface was
available in the development environment. The computer-use inventory exposed
only Codex MCP Apps and the in-app browser. No connector was mutated, no
message was sent, and no credential or external process was started. The
official public-surface evidence and the precise unverified conditions are in
[`grok-bot-public-surface.md`](grok-bot-public-surface.md).
