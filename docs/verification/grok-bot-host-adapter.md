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

## Adversarial runtime audit

Date: 2026-11-30 (Asia/Seoul)

This round inspected the complete `origin/main...HEAD` diff and exercised the
focused integration tests, path mapping, receipt persistence, disconnect
recovery, malformed transport responses, output bounds, and module-size gate.
The open Draft PR checks were also inspected. At the start of the round, the
repository checks were green for Ruff, MyPy, Bridge TypeScript, module size,
boundary, envelope, and Claude SDK, while the Python 3.12 and Windows sandbox
jobs were still pending.

The audit found and fixed these concrete contract risks.

- `resolve_dispatch_workspace()` evaluated the host `Path` before checking the
  POSIX VM root. On a Windows host, `PureWindowsPath("/workspace").is_absolute()`
  is false, so a VM cwd could be interpreted as a host-relative path. The
  mapper now checks POSIX VM containment first, with a simulated Windows-host
  regression test.
- Requested artifact paths were validated once as host paths and later treated
  as VM paths during collection. An approved absolute host artifact could pass
  request preparation and fail during receipt creation. Both stages now use
  `resolve_artifact_path()` and the regression suite covers absolute host and
  VM paths.
- NUL bytes reached `Path.resolve()` and leaked a raw `ValueError`. All host,
  VM, dispatch, and artifact path entry points now raise `VMPathError`.
- `VMExecutionReceipt` did not persist `artifact_paths`, so a restarted
  runtime could resume the command without recollecting the requested files.
  The field is now serialized and restored, and the JSON restart test verifies
  artifact collection after resume.
- Receipt lookup returned the first matching dispatch when multiple sessions
  shared a dispatch ID. Memory and JSON stores now fail closed with
  `VMRuntimeError` for ambiguous matches.
- A persisted receipt's VM cwd was trusted during resume. Resume now maps the
  stored VM cwd back through the approved workspace before invoking a
  transport, and a tampered receipt regression test proves that an outside VM
  path is rejected before transport calls.
- `stderr` was unbounded even though `stdout` was capped, and artifact hashing
  loaded each complete file into memory. stderr is now capped in both the
  receipt and raw payload, while hashing streams 1 MiB chunks.
- Separate runtime instances sharing one JSON receipt directory could both
  observe a missing receipt and start the same VM command. The JSON store now
  claims a new receipt with an atomic hard-link operation; a second runtime
  sees the running receipt and enters recovery without replaying the command.
- A command transport response containing only `error` was previously inferred
  as a successful zero-exit response. Error-bearing and explicit `error`
  statuses now produce terminal failed receipts, and the regression test
  proves the error is retained.
- A VM root containing `..` could serialize an escaping VM cwd even though
  host-side mapping later rejected some paths. VM-root configuration now fails
  closed at construction, and output-limit type validation rejects malformed
  runtime configuration before execution.

The initial focused run passed 56 tests. The new unit coverage passes 38 tests,
and the full focused command passes 70 tests after the fixes. The direct
initial reproductions were a raw `ValueError` for `map_host_path("bad\\x00name")`
and 100 stored stderr characters with `max_output_chars=16`. After the fixes,
the same probes return `VMPathError` and 16 stored stderr characters.

Commands run for this round:

```text
uv run pytest tests/unit/integrations/ tests/integration/host/ -q
uv run ruff format --check src/ouroboros/integrations tests/unit/integrations tests/integration/host
uv run ruff check src/ouroboros/integrations tests/unit/integrations tests/integration/host
uv run mypy src/ouroboros
python3 scripts/check-module-size.py --baseline-ref origin/main
```

The live paid Grok Bot account and provider-side VM remain unverified. The
runtime evidence in this entry uses deterministic fake command and MCP
transports.

## Evolution round 2: concurrency and state-lifecycle audit

Date: 2026-11-30 (Asia/Seoul)

The round-2 audit inspected the complete branch diff, ran the focused suite,
and stress-tested high-cardinality dispatches with an in-memory sink receipt
store. Three concrete issues were reproduced:

- 5,000 unique successful dispatches left 5,000 per-key `asyncio.Lock`
  objects in `VMPersonalAgentRuntime` and produced about 7.6 MiB of retained
  allocation in the pre-fix `tracemalloc` comparison.
- A remote response containing an artifact path outside the workspace raised
  `VMPathError` after the `running` receipt had been persisted, leaving the
  receipt nonterminal and making the failure invisible to durable recovery.
- An unknown remote status such as `mystery-state` was stored as a nonterminal
  receipt without an error, so retries could not distinguish an invalid
  provider response from a resumable execution.

The runtime and host adapter now share an idle-cleaning keyed lock pool. The
same 5,000-dispatch stress run leaves zero active lock entries after all
operations complete. Response parsing now converts artifact and payload
validation failures into terminal failed receipts, and unknown provider
statuses fail closed with an explicit error. New tests cover the stress path,
malformed artifact response, unknown status, and host lock cleanup.

Round-2 verification:

```text
uv run pytest tests/unit/integrations/ tests/integration/host/ -q
74 passed
uv run ruff format --check src/ tests/
uv run ruff check src/ tests/
uv run mypy src/ouroboros
python3 scripts/check-module-size.py --baseline-ref origin/main
```

The focused runtime and host checks pass locally. Live paid Grok Bot account
and provider-side VM execution remain unverified.

The repository-wide `uv run pytest` attempt under local Python 3.14 reached
9,739 passed, 119 skipped, and 1 xfailed before it was stopped after three
unrelated failures: two existing cleanup tests in
`tests/unit/boundary/test_base_regression.py` and one output-contract test in
`tests/unit/cli/test_run_successors.py`. The touched integration/runtime
tests and all required repository gates passed independently.

## Evolution round 3: cancellation, corrupt receipt, and MCP response audit

Date: 2026-11-30 (Asia/Seoul)

This round inspected the complete `origin/main...HEAD` diff, checked Draft PR
#3130, reviewed the runtime receipt transitions, and ran direct failure probes.
The local `co status` snapshot showed 7.3 GiB available memory, 23 GiB free
swap, and 11% `/tmp` tmpfs use before the additional test work.

The audit found three concrete failure modes.

- Cancelling a host task while the VM transport was in flight left the durable
  receipt in `running` with no recovery marker. A later retry could not tell
  whether the host task had been interrupted or was still active.
- `JsonVMReceiptStore.find()` skipped malformed final JSON files and returned
  `None` or another matching receipt. This hid durable-state corruption during
  restart lookup.
- A standard MCP result containing only text content was rejected when it had
  no `structuredContent`. Public MCP tools may return JSON or plain command
  output in text content.

The direct pre-fix probes reproduced `running / False / None` for cancellation,
`None` for lookup through a corrupt JSON file, and `VMTransportError` for the
content-only MCP result.

The runtime now persists a `disconnected` recovery receipt before re-raising an
external cancellation, fails closed on malformed JSON during lookup, and
accepts MCP text content as either a JSON response object or command output.
The test suite covers cancellation followed by a no-replay retry, corrupt-store
lookup, JSON text content, and plain text content.

Round-3 verification so far:

```text
uv run pytest tests/unit/integrations/test_vm_agent_runtime.py -q
45 passed
uv run ruff format --check src/ouroboros/integrations tests/unit/integrations tests/integration/host
10 files already formatted
```

The live paid Grok Bot account and provider-side VM execution remain
unverified. The runtime evidence in this entry uses deterministic fake command
and MCP transports.

## Evolution round 4: architecture math and reviewer walkthrough audit

Date: 2026-11-30 (Asia/Seoul)

This round reviewed the complete `origin/main...HEAD` diff, inspected the open
Draft PR #3130 checks, and ran direct probes before changing the runtime. The
pre-fix probes reproduced three concrete contract gaps.

- With a host root nested under the VM root, an absolute host dispatch path was
  mapped twice. For example, a host path ending in `host/src` became
  `host/host/src`, so a valid host cwd could execute in the wrong directory.
- A caller-supplied blank `idempotency_key` was accepted as the literal
  correlation key. That key could collapse unrelated requests into one durable
  receipt and was inconsistent with the required non-empty dispatch fields.
- A provider response of `status=completed` with `exit_code=7` was recorded as
  successful completion, losing the command failure in the terminal receipt.

The runtime now gives an absolute path already contained by the approved host
root host-path precedence before interpreting it as VM notation. Explicit VM
paths still pass through `map_vm_path()`, including its resolved containment
check. Explicit idempotency keys must contain non-whitespace text and no NUL
bytes. A completed response with a nonzero exit code is converted to a failed
receipt with the exit code preserved in the error evidence.

New automated coverage proves the overlapping-root mapping, invalid-key
rejection, and nonzero-exit conversion. The existing 512-dispatch lock stress
test remains green, and the focused suite completed in 2.06 seconds with 83
tests passing. The repository-wide Ruff, MyPy, module-size, and deterministic
focused acceptance gates all passed after the changes.

Round-4 verification:

```text
uv run ruff format --check src/ tests/
1949 files already formatted
uv run ruff check src/ tests/
All checks passed!
uv run mypy src/ouroboros
Success: no issues found in 819 source files
python3 scripts/check-module-size.py --baseline-ref origin/main
module-size: OK (818 modules, cap 2000, 23 grandfathered)
uv run pytest tests/unit/integrations/ tests/integration/host/ -q
83 passed in 2.06s
uv run ruff check src/ouroboros/integrations tests/unit/integrations tests/integration/host
All checks passed!
```

No root `STATUS.md` exists in the final worktree or branch diff; the tracked
root `STATE.md` remains the required execution anchor. The live paid Grok Bot
account and provider-side VM execution remain unverified. The runtime evidence
in this entry uses deterministic fake command and MCP transports.

## Evolution round 4 continuation: durable host state and sparse polling

Date: 2026-11-30 (Asia/Seoul)

This follow-up audit re-read the full integration diff and compared the
documented restart contract with the actual host adapter lifecycle. Three
additional concrete gaps were reproduced before the fixes:

- The host adapter's duplicate-start cache existed only in memory. Recreating
  the adapter after a host restart called `ouroboros_start_auto` again for the
  same explicit conversation request.
- A normal `ouroboros_job_wait` snapshot can omit
  `pending_host_dispatches` when there is no new event. The adapter previously
  treated omission as an empty list and lost an actionable dispatch. A stale
  lower cursor could also move the local cursor backwards and replay events.
- Python accepted `True` as a timeout and a string as an iterable of artifact
  paths. Those values crossed the VM request boundary as misleading runtime
  settings (`1` second or one-character paths).

The adapter now provides `JsonHostReceiptStore`, uses a deterministic key from
the host session, explicit command, goal/resume target, and cwd, and atomically
stores the latest receipt after start, wait, submission, result, and cancel.
Sparse polling preserves pending dispatches when the field is absent and keeps
the cursor monotonic. `VMExecutionRequest` and `VMPersonalAgentRuntime` reject
the ambiguous VM inputs before a transport call.

New automated coverage proves all three fixes:

- `test_json_receipt_store_prevents_a_duplicate_start_after_host_restart`
  persists a cursor update and reloads it through a fresh adapter while the
  fake host receives only one start call.
- `test_sparse_wait_snapshot_preserves_pending_dispatch_and_cursor` verifies
  pending dispatch retention and stale-cursor rejection.
- `test_vm_request_rejects_boolean_timeout_and_string_artifact_iterables` and
  `test_execute_command_rejects_a_single_artifact_string` verify the VM input
  boundary.

Round-4 continuation evidence:

```text
uv run pytest tests/unit/integrations/ tests/integration/host/ -q
87 passed
uv run ruff check src/ouroboros/integrations tests/unit/integrations tests/integration/host
All checks passed!
uv run mypy src/ouroboros
Success: no issues found in 819 source files
python3 scripts/check-module-size.py --baseline-ref origin/main
module-size: OK (818 modules, cap 2000, 23 grandfathered)
```

The durable receipt store, fake MCP/command transports, and sparse polling
cases are **[Verified locally]**. VM and host execution remain
**[Simulated VM/Fake Host E2E]**. A paid live Grok Bot account, provider VM,
private Bot API, and cloud-side execution remain **[Unverified: live paid
Grokbot account]**.

## Evolution round 6: realistic host journey and failure recovery simulation

Date: 2026-11-30 (Asia/Seoul)

The adversarial audit re-read the complete branch diff, checked Draft PR #3130,
ran the focused suite and repository gates, and used small direct probes before
the Round 6 changes. Three concrete contract gaps were reproduced.

- A custom host receipt store implementing the pre-atomic `get` and `put`
  methods raised `AttributeError` during the first explicit start because the
  adapter called `put_if_absent` unconditionally. The documented compatibility
  path existed in the PR boundary but not in the implementation.
- Host lifecycle payloads accepted truthy strings. A response with
  `is_terminal: "false"` became a terminal receipt, and the cursor parser
  silently converted malformed values such as `"2"` to zero. Both behaviors
  could corrupt restart state or hide progress.
- A VM MCP transport returning Ouroboros's internal `Result.ok(...)` envelope
  was treated as an unrecognized payload. The host-side adapter already
  unwrapped this envelope, but the VM-side public MCP adapter did not.

The adapter now uses a read/write compatibility fallback for legacy receipt
stores, preserves the atomic claim path for stores that implement it, validates
status, boolean, and cursor types at the host boundary, and derives terminal
state from terminal statuses. VM MCP normalization unwraps internal Result
envelopes without adding an optional SDK dependency.

The new integration journey starts with an explicit `/ouroboros` request,
receives a host dispatch, runs it through a fake VM transport that disconnects
after accepting execution, recreates the runtime with the same JSON receipt
store, resumes the saved execution ID, submits the recovered result, and reads
the final verification evidence. It asserts one VM execute call and one resume
call, so the simulated restart does not replay the command.

New automated coverage includes:

- `test_start_supports_a_legacy_receipt_store_without_atomic_claim`
- `test_lifecycle_flags_reject_string_values_instead_of_coercing_them`
- `test_cursor_rejects_ambiguous_wire_values_instead_of_silently_resetting`
- `test_host_transport_unwraps_internal_result_envelopes`
- `test_mcp_transport_unwraps_internal_result_envelopes`
- `test_host_and_vm_journey_recovers_a_disconnected_worker_after_restart`

Round-6 evidence:

- **[Verified locally]** The focused acceptance suite passes with 97 tests.
- **[Verified locally]** Touched-path Ruff format and lint pass after the
  changes. Repository-wide Ruff and MyPy remain required before the final
  commit.
- **[Simulated VM/Fake Host E2E]** The linked recovery journey uses deterministic
  fake host and VM transports. No provider-side execution is claimed.
- **[Unverified: live paid Grokbot account]** No paid live Grok Bot account,
  provider VM, private Bot API, or cloud-side execution was available.

## Round 7 p99, backpressure, and resource-ceiling audit

Round 7 was audited on **2026-11-30** at the branch tip before the final gate run.

The adversarial pass reproduced three concrete weaknesses in the Round 6 runtime.

- Unique dispatches had only per-correlation locking. A burst could create an unbounded set of transport calls and waiting tasks.
- Artifact collection hashed every returned file synchronously without a byte ceiling. A large artifact could monopolize the event loop and delay unrelated work.
- A provider could return an unbounded artifact list before the receipt path validated it, increasing CPU and memory pressure during response normalization.

The runtime now uses bounded admission with configurable `max_concurrent_executions` and `max_queue_size`. Excess callers receive `VMBackpressureError` before a durable execution claim is created. `resource_snapshot` exposes active and queued counts for host health reporting. Artifact collection limits both path count and total bytes hashed per response.

New automated coverage includes a blocking burst that proves one active execution, one queued execution, and deterministic rejection of the third caller. A 32-dispatch burst proves active work never exceeds a three-execution ceiling. Artifact tests prove both byte and path limits fail closed.

The local burst benchmark used 64 fake VM calls with a 3 ms service delay and a four-execution ceiling. It measured `max_active=4`, `p50=29.40 ms`, `p99=52.08 ms`, and `wall=59.35 ms`. The final resource snapshot was `active_executions=0` and `queued_executions=0`.

Round 7 evidence is **[Verified locally]** for the focused integration suite, targeted Ruff, the burst benchmark, and the source changes. VM execution remains **[Simulated VM/Fake Host E2E]**. A paid live Grok Bot account, provider-side VM, private Bot API, and cloud execution remain **[Unverified: live paid Grokbot account]**.

## Evolution round 28: architecture math and reviewer walkthrough audit

Date: 2026-11-30 (Asia/Seoul)

This round audited the complete `origin/main...HEAD` diff, checked Draft PR
#3130, reran the focused integration suite, repository Ruff, MyPy, module-size,
and existing burst and stress coverage, then ran three direct pre-fix probes.
The probes found these concrete gaps:

- A standard MCP envelope containing only JSON in `content` was rejected when
  `structuredContent` and `meta` were absent. The pre-fix result was
  `HostAdapterError: MCP response did not contain a recognized Ouroboros
  payload`, so a public text-only JSON response could not start or advance a
  host lifecycle.
- A restored host receipt with `status=completed` and a stale
  `is_terminal=false` flag remained nonterminal. The pre-fix value of
  `receipt.is_terminal` was `False`, allowing a restarted host loop to poll a
  completed job again.
- A persisted VM receipt with `status=mystery-state` was accepted as a
  resumable nonterminal record. The pre-fix probe called the fake transport's
  `resume` once and returned `completed`, allowing an unrecognized durable
  state to authorize a remote operation.

The host response normalizer now parses a JSON object from text content when
the standard structured fields are absent, while still rejecting non-JSON
plain text as an unrecognized lifecycle payload. Restored host receipts derive
terminal state from the terminal status set, so a stale boolean cannot reopen
a completed job. `VMExecutionReceipt` now enforces the finite persisted state
set (`running`, `disconnected`, `recovery_required`, `timed_out`, `completed`,
or `failed`) at construction and JSON restore; an unknown state fails closed
before workspace mapping or transport resume.

The architecture walkthrough records these invariants:

- `active_executions <= max_concurrent_executions` and
  `active_executions + queued_executions <= max_concurrent_executions +
  max_queue_size`; the burst tests observe zero counters after release.
- A dispatch receipt is claimed before VM execution, and only a stored
  execution ID can authorize resume; an invalid stored state authorizes none.
- Host cursors are monotonic and omitted pending dispatch fields preserve the
  last actionable set; restored terminal status is monotonic as well.
- Artifact count and hashed bytes remain bounded by the configured path and
  byte ceilings, with the existing directory-relative no-follow hash test
  covering a parent-symlink swap.

The 64-dispatch deterministic burst benchmark used a 3 ms fake VM service and
a four-execution ceiling. It observed `max_active=4`, `p50=29.44 ms`,
`p99=51.59 ms`, `wall=59.25 ms`, and a final snapshot of
`active_executions=0, queued_executions=0`.

New automated coverage:

- `test_wire_response_normalization_parses_json_text_content_without_structured_content`
- `test_restored_terminal_status_overrides_a_stale_non_terminal_flag`
- `test_persisted_unknown_receipt_status_fails_before_resume`

Round-28 verification:

```text
uv run pytest tests/unit/integrations/ tests/integration/host/ -q
112 passed in 4.41s
uv run ruff format --check src/ouroboros/integrations tests/unit/integrations tests/integration/host
12 files already formatted
uv run ruff check src/ouroboros/integrations tests/unit/integrations tests/integration/host
All checks passed
uv run ruff check src/ tests/
All checks passed
uv run mypy src/ouroboros
Success: no issues found in 819 source files
python3 scripts/check-module-size.py --baseline-ref origin/main
module-size: OK (818 modules, cap 2000, 23 grandfathered)
```

The focused tests, source gates, receipt invariants, path containment, and
deterministic burst/stress probes are **[Verified locally]**. The host and VM
journey still uses deterministic fake transports and is **[Simulated VM/Fake
Host E2E]**. No paid live Grok Bot account, provider VM, private Bot API, or
cloud-side execution was available, so those remain **[Unverified: live paid
Grokbot account]**. Root scratch `STATUS.md` was removed from the branch; no
scratch root file is part of the Round-28 diff.
