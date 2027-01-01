# Cloud runtime evolution audit — 2026-11-30

## Scope

Audited `origin/main...HEAD` for cloud-runtime security, state integrity, path
isolation, deterministic bundle recovery, and failure reporting. The audit was
performed in the assigned worktree on branch
`feat/cloud-sandbox-runtime-20261130`; no PR was merged.

## Findings and fixes

1. **Forged checkpoint identity could pass verification.** A planned single
   `true` step with its persisted checkpoint index changed from `0` to `99`
   still passed when return code and evidence were otherwise complete. The
   verifier now requires contiguous checkpoint positions and exact command
   correspondence with the plan, and records `invalid_checkpoints` in the
   receipt.
2. **Evidence accepted an out-of-range step number.** A caller could record
   evidence for step `1` when only step `0` existed. The driver now rejects
   explicit evidence steps outside the current plan.
3. **Unsafe import targets could cause partial replacement.** Bundle import
   validated the state target but could replace state before discovering a
   symlinked or non-regular `bootstrap.sh`. Import now validates all state and
   bootstrap targets before creating or replacing files; the regression test
   confirms the prior checkpoint and outside target remain unchanged.
4. **Malformed local state was reported as a raw filesystem exception.** A
   directory at `state.json` reached `read_text()` and raised `IsADirectoryError`.
   The store now rejects non-regular state files with a stable `ValueError`.
5. **The Python 3.12 CI fixture was not portable.** The branch's full CI run
   exposed a clone commit that depended on runner-global Git identity, and the
   environment test depended on permission bits rather than effective access.
   The fixture now configures its cloned repository locally, and environment
   detection uses `os.access()` for writable HOME/XDG/runtime paths.
6. **Checkpoint continuation metadata was not covered by verification.** A
   checkpoint with the correct index and command but a forged `next_step` value
   still satisfied the earlier verifier. The verifier now requires each
   checkpoint to advertise its contiguous position in the plan.
7. **Imported state accepted malformed execution inputs.** Version strings and
   whitespace-only plan commands could be loaded from a hand-edited or legacy
   state file. State decoding now accepts only version 1, string seeds, and
   non-empty commands, and rejects evidence that targets a nonexistent step.
8. **Git patch export silently dropped generated files.** `git diff` does not
   include untracked files, so a cloud-created output disappeared during a
   bundle roundtrip. Export now encodes safe, non-ignored regular files as
   binary-safe Git creation patches and rejects unsafe or oversized payloads.
9. **Patch import published state before applying the patch.** A failed patch
   subprocess could leave the destination checkpoint claiming a result that
   was never applied. Import now applies the validated patch before replacing
   the portable state, with a fault-injection regression test for the failure
   path.
10. **Bootstrap CLI override used shell word splitting.** A crafted
    `OUROBOROS_CLOUD_CLI` value could alter the command and its arguments. The
    generated helper now expands the override as one quoted executable path.

## Empirical checks

- `uv run pytest tests/unit/cloud tests/unit/cli/test_cli_telemetry.py -q` —
  **36 passed**.
- `uv run pytest tests/ -k 'cloud' -q` — **41 passed, 8 skipped**.
- `python3 scripts/check-module-size.py --baseline-ref origin/main` — **OK**.
- `uv run ruff format --check src/ tests/` — **OK**.
- `uv run ruff check src/ tests/` — **OK**.
- `uv run mypy src/ouroboros` — **OK**.
- `python3 scripts/check-module-size.py --baseline-ref origin/main` after the
  round-1 changes — **OK**.
- The cloud subset after the round-1 changes — **41 passed, 8 skipped**.
- Existing remote PR run `46303441439` had **38,883 passed, 319 skipped,
  1 xfailed, 2 failed** before this round; both failures were addressed by
  the local Git fixture and effective-access changes. A replacement CI run is
  required to independently confirm the remote result.
- Aside then completed a fresh temporary ChatGPT Work smoke test and observed
  Linux `6.18.57` plus `{"roundtrip":true}` from a cloud-hosted workspace.
  The test did not inspect existing/private chats or account settings. The
  live result is complementary to, not a replacement for, the deterministic
  local test suite.

## Residual risks

`CloudDriver.next()` intentionally has no subprocess timeout, so a host-turn
command can occupy its caller indefinitely. Adding a timeout would change the
declared execution contract and remains a separate, explicitly owned follow-up.

## Round 3 — crash, disconnect, and restart audit

Round 3 audited the `58797a932dfaa5f64f88616e054c9196595aa899` tree before
changes and concentrated on host-turn interruption boundaries. Three concrete
gaps were reproduced:

1. A command could perform an external side effect and then lose its caller
   before the checkpoint write, causing the next host turn to execute it again.
2. A fresh `CloudDriver` process had no dedicated regression proving that a
   completed cursor remains a no-op after restart.
3. A hand-edited or transferred mid-step state had no schema contract for the
   interrupted command, so recovery behavior was undefined.

The fix adds a durable `in_flight` intent before every subprocess launch,
rejects replay with `CloudRecoveryRequired`, adds `cloud recover` for explicit
outcome acknowledgement, validates the intent against `next_step` and the
planned command, and clears it only when the checkpoint is persisted. Replanning
explicitly discards an abandoned intent. Parametrized crash tests cover every
step position in a three-step workflow and assert the side-effect stream remains
exactly `012`.

The negative verification contract was rechecked: `init`-only, empty-plan,
failed-returncode, missing/empty evidence, whitespace-only evidence, and
interrupted-step states all return `False`; the CLI emits exit code 1 for the
failed and whitespace evidence workflows. A completed workflow in a fresh
driver returns no pending step and does not replay its side effect.

Round 3 evidence in the working tree:

- `uv run pytest tests/unit/cloud tests/unit/cli/test_cli_telemetry.py -q` —
  **51 passed**.
- `uv run pytest tests/ -k 'cloud' -q` — **56 passed, 8 skipped**.
- `python3 scripts/check-module-size.py --baseline-ref origin/main` — **OK**.
- `uv run ruff format --check src/ tests/` — **OK**.
- `uv run ruff check src/ tests/` — **OK**.
- `uv run mypy src/ouroboros` — **OK**.

The ChatGPT Work / Aside Linux smoke result in the earlier section is retained
as historical evidence from the prior round. Round 3 did not open a new web
chat or claim a new live result; all Round 3 crash and recovery evidence is
local and deterministic. The external task log was outside the assigned
worktree and was not modified.

## Round 4 — architecture math and reviewer walkthrough

Round 4 audited the `a32a16a405c03a6b7f13d138bf2a950bf1bb29b4` tree before
changes. The review used the PR boundary in the description: workspace-local
state, deterministic host turns, fail-closed verification, and portable
bundle transfer. Three additional concrete gaps were reproduced and fixed:

1. **Evidence could be assigned to a future step.** A caller could record
   non-empty evidence for step `1` after planning two steps but before running
   either step. The driver now requires an explicitly targeted step to be less
   than `next_step`; a regression test proves the future assignment is
   rejected.
2. **XDG data detection was incomplete.** When `XDG_CONFIG_HOME` was set,
   detection ignored `XDG_DATA_HOME`, and when either variable was absent it
   did not consistently evaluate the HOME-based default. Detection now checks
   config and data independently and walks a writable HOME ancestor for
   missing default directories. A restricted-data-home test covers the
   asymmetric case.
3. **Manifest integrity did not authenticate bootstrap semantics.** A bundle
   could replace `bootstrap.sh` and update its manifest checksum, causing
   import to install arbitrary bootstrap content. Import now accepts only the
   exact generated bootstrap payload, with a tampered-payload regression test.

### Verification math

For `N` planned steps, verification requires all of the following: `N > 0`,
`len(checkpoints) = N`, `next_step = N`, no in-flight intent, every checkpoint
has index `i`, command `plan[i]`, continuation `i + 1`, and return code `0`,
and the set of completed-step evidence indexes contains every `i` in
`0..N-1`. Evidence strings are trimmed before checking emptiness. Verification
also persists a bounded receipt; the last 64 receipts are retained.

### Verified versus unverified matrix

| Area | Evidence | Status and limit |
| --- | --- | --- |
| State durability | Atomic state writes, lock serialization, restart and crash tests | Verified locally; filesystem durability depends on the host filesystem. |
| Verification failure modes | Init-only, empty plan, failed return code, empty/whitespace evidence, forged checkpoints, future evidence | Verified by unit and CLI tests; evidence remains caller-supplied observation. |
| Bundle integrity | Path/member checks, manifest checksums, bootstrap payload check, patch conflict and injected patch failure tests | Verified locally; bundles are not cryptographically signed. |
| Cloud detection | `/workspace`, cloud flags, HOME, both XDG locations, runtime/socket limits | Verified with isolated environment fixtures; provider-specific variables remain advisory. |
| Live ChatGPT Work | Earlier temporary-chat check recorded Linux `6.18.57` and `{"roundtrip":true}` | Historical evidence only; Round 4 did not open a new web chat. |
| Command execution | Ordered `/bin/sh -c` host turns and `GIT_TERMINAL_PROMPT=0` | Verified; no subprocess timeout is promised or implemented. |

### Reviewer walkthrough

1. Run `cloud init` and `cloud plan`; inspect `.ouroboros-cloud/state.json`.
2. Run `cloud next` once per planned command. Each turn writes an in-flight
   intent before execution and a plan-matched checkpoint after execution.
3. Record evidence with the completed step index. A future index is rejected.
4. Run `cloud verify`; inspect the JSON receipt and require exit code `0`.
5. Export and import a bundle. Import checks the state schema, manifest,
   generated bootstrap, Git base, and patch applicability before publishing
   the restored state.

### Round 4 empirical evidence

- `TMPDIR=/tmp uv run pytest tests/unit/cloud/test_runtime.py -v` — **45
  passed**.
- `TMPDIR=/tmp uv run pytest tests/unit/cloud tests/unit/cli/test_cli_telemetry.py
  -q` — **54 passed**.
- `python3 scripts/check-module-size.py --baseline-ref origin/main` — **OK**.
- `uv run ruff format --check src/ tests/` — **OK**.
- `uv run ruff check src/ tests/` — **OK**.
- `uv run mypy src/ouroboros` — **OK**.
- `python3 scripts/check-module-size.py --baseline-ref origin/main && uv run
  pytest tests/ -k 'cloud' -q` — **59 passed, 8 skipped**.
- `uv run pytest -q` was not completed in Round 4, so no full-suite result is
  claimed for that round.

The separately requested external task log is outside this assigned
worktree, so it was not modified. The repository report is the authoritative
in-worktree record for this round.

## Round 5 — CI audit, cross-module regression, and clean-diff review

Round 5 audited the `0b03a6231e54378d2f6dc7c407d384b5b17433c1` tree and its
complete `origin/main...HEAD` diff. The existing PR #3129 remained open and
Draft throughout the audit. Four concrete weaknesses were reproduced or
identified at the runtime and CLI boundary:

1. **Replanning reused stale evidence.** After a completed plan was replaced
   with a new plan, the previous evidence records remained attached. A second
   plan could therefore inherit observations from the first plan. Replanning
   now clears evidence, and both driver-level and CLI-level tests prove that a
   fresh plan cannot verify until new step evidence is recorded.
2. **Replanning reused an obsolete Git patch base.** The first plan's
   `git_base_revision` survived later plans, so a bundle exported after a
   commit between plans could include unrelated earlier changes. A new plan
   now records the current HEAD and branch as its patch base. A Git-backed
   regression test proves the revision changes with the plan.
3. **The direct evidence API had an unstable type boundary.** A non-string
   evidence name raised `AttributeError` from `.strip()` instead of the
   documented validation failure. The driver now rejects non-string names with
   `ValueError`, covered by a unit test.
4. **Dangling state-directory symlinks lacked an explicit import regression.**
   The existing early symlink guard already rejected them, but the absence of
   a test left that protection vulnerable to future refactoring. A regression
   test now exercises the dangling-target case before any bundle state can be
   written.

### Round 5 empirical evidence

- `TMPDIR=/tmp uv run pytest tests/unit/cloud/test_runtime.py -q` — **49
  passed** after the Round 5 fixes.
- `uv run pytest tests/unit/cloud/test_cli.py
  tests/unit/cli/test_cli_telemetry.py -q` — **10 passed** after the Round 5
  fixes.
- `TMPDIR=/tmp uv run pytest tests/unit/cloud/test_runtime.py
  tests/unit/cloud/test_cli.py tests/unit/cli/test_cli_telemetry.py -q` — **59
  passed** after the Round 5 fixes.
- `python3 scripts/check-module-size.py --baseline-ref origin/main` — **OK**.
- `uv run ruff format --check src/ tests/` — **OK**.
- `uv run ruff check src/ tests/` — **OK**.
- `uv run mypy src/ouroboros` — **OK**.
- The deterministic cloud acceptance command was rerun after the Round 5
  fixes and recorded **64 passed, 8 skipped**.
- Negative verification remains explicit. `init`-only, empty plan, failed
  return code, missing evidence, empty evidence, whitespace-only evidence,
  malformed checkpoints, and interrupted execution all return `False`. The
  CLI failure cases return exit code `1`. The replan CLI regression also
  returns exit code `1` until fresh evidence is recorded.
- The full GitHub Actions workflow was audited from `.github/workflows/lint.yml`,
  `.github/workflows/test.yml`, and `.github/workflows/module-size.yml`. The
  required local gates cover the same Ruff, MyPy, Python 3.12, and module-size
  paths. The remote checks shown before this round were green for the prior
  PR head. A fresh remote result is required after the Round 5 push.

### Round 5 live-environment characterization

No new ChatGPT Web or Aside session was opened during Round 5. The earlier
temporary-chat observation remains historical evidence only and records Linux
`6.18.57` plus `{"roundtrip":true}`. Round 5 claims local deterministic
verification and CI configuration audit, not a new live browser result.

### Round 5 residual risk

`CloudDriver.next()` still has no subprocess timeout. A host-turn command can
occupy its caller indefinitely. This remains an explicitly owned follow-up
because adding cancellation semantics would change the declared execution
contract.

## Round 6 — real-process journey and failure recovery simulation

Round 6 audited the complete `origin/main...HEAD` diff and the open Draft PR
#3129 before making changes. Three concrete verification gaps remained:

1. Existing cloud CLI coverage used `CliRunner` in one Python process, so it
   did not prove that a fresh console process can resume state across host
   turns or exercise the actual module entry point.
2. Existing restricted-host checks were unit-level observations. No end-to-end
   journey combined missing HOME/XDG directories, cloud detection, forced
   noninteractive Git, and workspace-local state in separate processes.
3. An interrupted in-flight step raised an unstructured exception from the
   CLI, and no console-process regression covered recovery followed by bundle
   transfer and verification.

The fixes add three subprocess journey tests under
`tests/unit/cloud/test_process_journey.py`. They run `python -m ouroboros`
across fresh processes, simulate a disconnect after the durable in-flight
marker, recover the observed result, verify a completed two-step workflow,
export and import its bundle, and confirm the imported state in a new process.
The CLI now emits a JSON `recovery_required` record with exit code `2`, which
lets a host turn route directly to explicit recovery. Separate process tests
also prove that a failed step and a replan without new evidence both fail
closed.

### Round 6 empirical evidence

- `uv run pytest tests/unit/cloud/test_process_journey.py -q` — **3 passed**.
- `uv run pytest tests/unit/cli/test_cli_telemetry.py -q` — **3 passed**.
- `python3 scripts/check-module-size.py --baseline-ref origin/main` — **OK**.
- `uv run ruff format --check src/ tests/` — **OK**.
- `uv run ruff check src/ tests/` — **OK** after the process-journey import fix.
- `uv run mypy src/ouroboros` — **OK**.

The safe live Aside check used a fresh ChatGPT Work chat and did not inspect
existing conversations or account settings. The managed cloud terminal
returned Linux `6.18.57` and `{'roundtrip': True}` for the requested smoke
test. The deterministic cloud gate recorded **67 passed, 8 skipped** after the
post-change run. The full-suite attempt is reported separately because it
includes unrelated baseline failures outside the cloud selection.

## Round 7 — P99 tail, backpressure, and resource ceilings

The adversarial review identified three concrete runtime gaps in the Round 6
implementation:

1. Plans, evidence, checkpoints, and captured command output had no explicit
   size or count ceiling. A large host turn could grow the JSON checkpoint and
   increase every later read/write tail.
2. A host command had no execution deadline. A blocked shell command could hold
   the workspace transaction indefinitely and prevent later turns from making
   progress.
3. Lock acquisition waited without a queue deadline. Concurrent host turns
   could accumulate behind a long step with no bounded failure signal.

The fixes are local to `ouroboros.cloud`: plans are capped at 256 steps,
commands at 16 KiB, evidence values at 128 KiB, captured stdout/stderr at
64 KiB, and evidence at 1,024 records. Steps default to a 300-second deadline
and record return code 124 when the deadline expires. Output that exceeds the
capture ceiling records return code 125. State lock acquisition defaults to a
30-second bounded wait and raises `CloudStateLockTimeout` when a turn cannot
enter the queue.

### Round 7 empirical evidence

- `uv run pytest tests/unit/cloud/ tests/unit/cli/test_cli_telemetry.py -q` —
  66 passed.
- An 8-worker, 32-step concurrent host-turn simulation completed in 266.9 ms;
  measured p99 call latency was 266.0 ms, with 6,344 bytes of persisted state
  and 32 bytes of command output. The run produced exactly one output byte per
  planned step.
- New negative tests cover plan/evidence ceilings, bounded output failure,
  timeout failure receipts, and cross-process lock backpressure.
- The existing CLI telemetry allowlist, failed-step verification, empty
  evidence verification, process-journey recovery, and bundle roundtrip tests
  remain green.

### Round 7 residual risks

The default deadline and ceilings are process-local policy values; callers that
need a different host budget must construct `CloudDriver` with explicit limits.
The command remains shell-based by design, so the runtime does not claim to
contain effects produced by a command that launches its own detached children.

## Round 8 — maintainer-readiness and failure-path audit

The adversarial review of `origin/main...HEAD` found three additional gaps:

1. Evidence names had no size limit. A valid single record could inflate the
   workspace-local state by megabytes and increase every later state rewrite.
2. Recovery accepted observed output through a separate path from normal
   execution. Oversized output could therefore fail late in persistence rather
   than receive the same bounded failure receipt as a regular host turn.
3. Bundle export wrote directly to its destination. An archive or filesystem
   failure after truncation could destroy a previously usable bundle.

The runtime now caps evidence names at 256 bytes, applies the normal output
ceiling and return code 125 during recovery, and writes bundles to a temporary
file before atomically replacing the requested destination. New regressions
cover all three cases, including preservation of an existing bundle when
archive creation fails.

### Round 8 empirical evidence

- `uv run pytest tests/unit/cloud tests/unit/cli/test_cli_telemetry.py -q` —
  **69 passed**.
- `uv run pytest tests/ -k 'cloud' -q` — **74 passed, 8 skipped**.
- `python3 scripts/check-module-size.py --baseline-ref origin/main` — **OK**.
- `uv run ruff format --check src/ tests/` — **OK**.
- `uv run ruff check src/ tests/` — **OK**.
- `uv run mypy src/ouroboros` — **OK**.
- `gh pr checks 3129 --repo Q00/ouroboros` reported all completed checks
  successful; the platform-specific runtime and Python 3.12 jobs had not yet
  produced a completed result at the time of inspection.
- Safe live Aside verification used a fresh ChatGPT Work chat and reached the
  managed cloud terminal. It reported Linux `6.18.57`, clone status `0`, and
  virtual-environment status `1`; installation and final verification were not
  run because `ensurepip` was unavailable and the image requested
  `python3.13-venv`. No live roundtrip pass is claimed.

## Round 9 — security, tenant isolation, and fault-injection audit

The adversarial review of `origin/main...HEAD` reproduced four weaknesses
inside the declared cloud-runtime boundary:

1. **Replanning could erase an unresolved host command.** A state with an
   `in_flight` command could be replaced by a new plan, losing the explicit
   recovery marker and allowing an external side effect to become
   unacknowledged. Replanning now raises `CloudRecoveryRequired` until the
   interrupted step is recovered, and the state-preservation regression proves
   the old plan and intent remain intact.
2. **Default cloud detection could merge project tenants.** When `/workspace`
   existed, an invocation from `/workspace/scratch/<project>` selected the
   mount root and therefore shared `.ouroboros-cloud` state across projects.
   Detection now uses the current directory unless a workspace or environment
   override is explicit, while still recognizing paths below `/workspace` as
   cloud mounts.
3. **State input accepted unbounded and non-standard values.** Direct state
   loads had no bounded read and evidence accepted IEEE NaN values that are not
   standard JSON. State reads and writes now enforce a 2 MiB limit, and JSON
   serialization rejects non-finite numbers.
4. **Import rollback stopped before late target failures.** If `git apply`
   succeeded and a later state or bootstrap write failed, the repository could
   retain the patch while the checkpoint remained old. Import now restores the
   patch and both target files on post-apply failure. A fault-injection test
   verifies the repository, checkpoint, and bootstrap path return to their
   prior state.

### Round 9 empirical evidence

- `python3 scripts/check-module-size.py --baseline-ref origin/main` — **OK**.
- The deterministic acceptance command — **78 passed, 8 skipped**.
- `uv run pytest tests/unit/cloud tests/unit/cli/test_cli_telemetry.py -q` —
  **73 passed**.
- `uv run ruff format --check src/ tests/` — **OK**.
- `uv run ruff check src/ tests/` — **OK**.
- `uv run mypy src/ouroboros` — **OK**.
- A restricted local process journey with isolated HOME/XDG paths,
  `CODEX_CLOUD=1`, `CHATGPT_WORK=1`, `OUROBOROS_NO_SOCKETS=1`, and
  `GIT_TERMINAL_PROMPT=0` returned `ISOLATED_CLOUD_ROUNDTRIP_OK` with a true
  verification receipt.
- A fresh ChatGPT Work chat completed the managed-cloud smoke test. The exact
  observed kernel output was `Linux ef5dd49b77b0 6.18.57 #1 SMP Tue Oct 20
  21:56:04 UTC 2026 x86_64 GNU/Linux`, and the temporary state-file roundtrip
  succeeded with `state_exists: True`.
- `uv run pytest tests/ -q -x` reached **267 passed, 18 skipped** before the
  first unrelated failure in
  `tests/integration/mcp/test_detached_job_worker.py::test_detached_job_survives_accepting_process_exit[None-normal]`,
  where the probe process exceeded its 15-second startup/exit wait. The
  cloud-selected acceptance suite remained green.

The working tree was checked for the scratch-root `STATUS.md`,
machine-specific absolute paths, and stale process-state wording. None remain.

## Round 11 — crash, disconnect, restart, and adversarial property audit

The adversarial review of `origin/main...HEAD` and the open Draft PR checks
found four concrete gaps at the host-turn boundary:

1. **Normal byte output was falsely classified as oversized.** The new
   streaming runner returns bytes, while the normalizer returns text. Comparing
   those values directly made even an empty successful command receive return
   code `125`, which caused 17 cloud regressions. The normalizer now checks the
   encoded size of the original value and preserves empty output and output at
   exactly the configured ceiling.
2. **Crash tests exercised a removed subprocess hook.** The runner moved from
   `subprocess.run` to Popen plus reader threads, but interruption tests still
   patched the old call and therefore did not prove the durable in-flight
   intent. The tests now interrupt the runner seam directly after recording a
   side effect and cover a launch-level OSError as well.
3. **Restart coverage stopped after one fresh driver.** A completed step was
   proven only across one restart. The regression now creates three fresh
   drivers and confirms every subsequent `next()` is a no-op, while the
   interrupted path rejects a second recovery acknowledgement and never
   replays the side effect.
4. **The most recent PR check had an unrelated Windows timeout failure.** The
   completed remote run reported
   `test_the_callers_timeout_path_leaves_nothing_behind` in the existing
   Windows execution-sandbox suite; it did not touch `ouroboros.cloud`. The
   local Windows-targeted selection on this host completed with 58 passed and
   40 skipped. A fresh remote run after this commit is required to distinguish
   that pre-existing platform failure from this cloud change.

### Round 11 empirical evidence

- `uv run pytest tests/unit/cloud tests/unit/cli/test_cli_telemetry.py -q` —
  **75 passed**.
- `python3 scripts/check-module-size.py --baseline-ref origin/main && uv run
  pytest tests/ -k 'cloud' -q` — **80 passed, 8 skipped**.
- `uv run ruff format --check src/ tests/` — **OK**.
- `uv run ruff check src/ tests/` — **OK**.
- `uv run mypy src/ouroboros` — **OK**.
- `uv run pytest tests/unit/runtime/test_exec_sandbox.py
  tests/unit/runtime/test_exec_sandbox_windows.py -n 0 -q` — **58 passed,
  40 skipped** on the current host.
- The new tests cover empty and exact-ceiling byte output, launch failure with
  restart recovery, three repeated fresh-process no-op restarts, and duplicate
  recovery acknowledgement rejection.

The full repository pytest run was started for independent audit coverage. Its
final result is recorded in the PR description and must not be represented as
cloud-suite evidence unless the process completes successfully.
