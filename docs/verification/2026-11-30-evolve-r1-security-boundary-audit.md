# Evolution Round 1 — security and boundary audit

Date: 2026-11-30
Scope: the captured `e8d3f17d` cloud runtime snapshot used to independently audit PRs #3129 and #3130.  The worktree has no configured `origin/main`, so the available parent commit was the comparison baseline.

## Baseline evidence

- GitHub checks were re-read for both PRs. PR #3129 still has the previously recorded Python 3.12 failure in run `46306082223`; PR #3130's listed checks pass in run `46306049135`.
- Before the fixes, the adversarial suite reproduced three strict xfails: stale evidence after replanning, duplicate host-side effects from concurrent `next()` calls, and loss of the `bootstrap.sh` executable bit on import.
- The baseline suite completed with `32 passed, 3 xfailed` using the existing cloud-runtime Python 3.14 environment.

## Findings and fixes

### F1 — evidence from a prior plan could satisfy a new plan

`CloudDriver.plan()` reset checkpoints and receipts but retained evidence. Replanning the same step index therefore allowed `verify()` to pass without fresh evidence. The plan path now clears evidence while holding the workspace lock, and the regression test passes.

### F2 — concurrent callers could duplicate shell side effects

Two processes could load the same checkpoint, run the same command, and overwrite the state with one apparent checkpoint. `CloudStateStore.lock()` now uses an exclusive lock file held across load, subprocess execution, and save; POSIX uses `flock`, Windows uses `msvcrt`, and the lock path rejects symlinks. The counter-based race regression now proves one execution and one checkpoint.

### F3 — imported bootstrap lost its executable mode

The archive emitted `bootstrap.sh` as executable, but the import temporary file defaulted to mode `0600`. Atomic file writes now accept an explicit mode; state uses `0600` and bootstrap uses `0755`. The import mode regression passes.

### F4 — patch import could leave a partial result after a later failure

The old order wrote state before applying the Git patch. Fault injection at patch application left a new state file even though no patch was applied. Import now snapshots existing targets, applies the patch before replacing state, and restores the patch and files if a later write or validation fails. Two injected failure tests cover failure before and after patch application.

### F5 — the state lock itself was a path-isolation edge

An attacker-controlled `.ouroboros-cloud/.lock` symlink could redirect locking outside the workspace. Root validation rejects symlink/non-file lock targets and POSIX open uses `O_NOFOLLOW` where available. The symlink regression preserves the outside file.

## Verification after fixes

- `38 passed` across the adversarial and upstream snapshot suites.
- `compileall` passed for the importable snapshot, cloud-v1 copy, and fuzz tests.
- Ruff passed for the changed audit/test scope with `TRY004` and the intentionally non-module `cloud-v1` directory name excluded; those rules were pre-existing style/contract findings and were not changed by this audit.
- `git diff --check` passed.
- The two cloud implementation copies are identical for `bundle.py`, `driver.py`, and `state.py`.

No PR was merged. No secret or token was written. No file outside this worktree was edited.
