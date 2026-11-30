# Round 8 maintainer-readiness audit

Date: 2026-11-30
Worktree: `/Users/san/.gemini/antigravity/scratch/night-20261130/worktrees/ouroboros-fuzz-lab`
Comparison: `origin/main...HEAD`

## Audit findings

The adversarial review covered the full 47-file fuzz-lab diff, the two cloud snapshot copies, the bounded process runner, bundle validation, state persistence, and the live Draft PR check lists for #3129 and #3130. It found four concrete maintenance or correctness gaps:

1. `uv run pytest fuzz_tests -q` failed during collection because the tests depended on an undocumented external `PYTHONPATH`. This made the lab's normal verification command non-reproducible.
2. The process runner's timeout was not actually bounded when a detached descendant inherited stdout or stderr. An 80 ms step waited about 3 seconds for the inherited pipe to close in the baseline reproduction.
3. Bundle validation called `TarFile.getmembers()` before enforcing its four-member allowlist. An archive with many metadata-only members could therefore accumulate unbounded archive metadata before rejection.
4. `snapshot/cloud-v1` and `snapshot/ouroboros/cloud` are intentionally duplicated artifacts, but the suite exercised only the importable copy. A future edit could silently leave the packaged copy stale.

## Changes

- Added `fuzz_tests/conftest.py` so a plain pytest invocation inserts the checked-in snapshot root.
- Replaced the cloud process runner's executor futures with daemon capture threads and a shared one-second capture deadline. If a descendant retains a pipe, the call returns with bounded/truncated capture state while the daemon drainer finishes later.
- Applied the process fix to both cloud snapshot copies.
- Changed bundle member enumeration to stream `TarFile.next()` and reject the fifth member before extracting payloads. The four-member cap matches the allowlist.
- Applied the archive fix to both cloud snapshot copies.
- Added Round 8 regressions for detached-pipe timeout behavior, early archive rejection, and byte-for-byte parity of the duplicated cloud artifacts.

## Evidence

The focused Round 8 tests passed after the changes:

```text
uv run pytest fuzz_tests/test_round8_maintainer_readiness.py -q
8 passed in 1.25s
```

The complete fuzz-lab suite passed after the changes:

```text
uv run pytest fuzz_tests -q
82 passed in 6.97s
```

Scoped Ruff format/check, MyPy (`814 source files`), compileall, and the performance marker passed. A broad `uv run pytest -q` run was intentionally stopped at 13% after reproducing baseline MCP detached-worker failures in `tests/integration/mcp/test_detached_job_worker.py`: the accepting probe did not exit within 15 seconds, and cleanup reported an uninitialized EventStore. That run did not reach a final repository-wide summary; the changed snapshot paths are covered by the complete passing fuzz suite above.

At the final pre-push live check, Draft PR #3133 had all listed checks passing. PR #3129 had all listed checks passing. PR #3130 had its non-Windows checks passing while `Runtime sandbox (Windows)` and `Test Python 3.12` were still pending; no remote PR was merged or modified by this audit.

## Limits

The detached descendant remains outside the killed process group by design; this fix bounds the caller and marks capture incomplete rather than claiming to terminate a process it cannot control. No paid VM/provider execution was available in this worktree. No PR was merged.
