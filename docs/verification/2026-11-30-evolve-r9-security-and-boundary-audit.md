# Round 9 security, input-validation, tenant-isolation, and fault-injection audit

Date: 2026-11-30
Stage: `evolve-r9-security-and-boundary-audit`
Worktree: `/Users/san/.gemini/antigravity/scratch/night-20261130/worktrees/ouroboros-fuzz-lab`
Compared against: `origin/main` at `35ce8911`

## Boundary and method

This round audited the captured cloud and runtime snapshots in the fuzz-lab
branch, including both mirrored cloud copies and both runtime copies. The
review contract in `CONTRIBUTING.md` requires findings to reproduce under the
snapshot's promised execution conditions and fixes to stay within the captured
runtime and its verification harness.

The pre-round suite passed 82 tests. Round 9 injected interrupted state, forged
future evidence, detached pipe descendants, and partial sandbox probe reports.

## Findings and fixes

### R9-1: replanning discarded an uncertain execution

After `_run_shell_command` raised after the active-step marker was persisted,
`CloudDriver.plan()` replaced the plan and cleared `active_step`. Reproduction
showed that an interrupted command could be abandoned without the explicit
inspection/retry decision required by the restart path. `plan()` now rejects an
active step and preserves the marker until the caller handles the uncertain
outcome.

### R9-2: evidence could be recorded before execution

`record_evidence("future", "observed", step=0)` succeeded while `next_step`
was still zero; after the command ran, `verify()` returned `True`. The same
forged state was accepted by the persisted-state parser. Evidence recording and
state loading now require a referenced step to be strictly before `next_step`.

### R9-3: detached descendants leaked pipe-drainer threads

A command that spawned a detached child holding inherited stdout/stderr pipes
left two `_capture` daemon threads alive after the direct command timed out
(`0 -> 2` threads in the baseline probe). The first close-based fix blocked on
Python's buffered reader and stretched the Round 8 timeout case to 5.058
seconds. POSIX drainers now use nonblocking reads and a shared stop event; the
final regression returns within the bounded capture window and leaves no
capture thread behind.

### R9-4: partial probe reports could claim a usable sandbox

`_matrix_confines()` accepted a confined report with all required outside
operations denied, `unchanged=True`, and an empty `inside` mapping because
`all(empty)` is true. The baseline probe confirmed all required operations and
the partial confined report was accepted (`True`). Validation now requires the
exact four inside mutation keys and the three emitted outcome values, failing
closed for partial or malformed reports.

## Verification evidence

- `uv run pytest fuzz_tests -q`: **90 passed in 7.74s**.
- `uv run pytest fuzz_tests/test_round7_performance.py -m performance -q`:
  **1 passed, 6 deselected in 0.77s**.
- `uv run ruff format src/ tests/`: **1,941 files left unchanged**.
- `uv run ruff check src/ tests/ --fix`: **passed**.
- Scoped Ruff over snapshots and fuzz tests: **passed**.
- `uv run mypy src/ouroboros`: **814 source files, no issues**.
- `uv run python -m compileall -q snapshot fuzz_tests`: **passed**.
- `git diff --check`: **passed**.
- The deterministic acceptance command for `CI_AND_FUZZ_REPORT.md` and the live
  feedback log: **passed**.
- Cloud and runtime mirror parity checks: **passed**.

The broad `uv run pytest -q` attempt was stopped at 5% after reproducing the
repository's existing MCP detached-worker failures: probe processes did not
exit within 15 seconds and cleanup reported an uninitialized `EventStore`.
Those tests do not import the captured snapshot files changed in this round;
the complete scoped fuzz suite remained green.

No PR was merged. No secrets, tokens, or external personal logs were added.
