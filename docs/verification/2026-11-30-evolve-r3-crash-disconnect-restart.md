# Evolution Round 3 — crash, disconnect, restart, and recovery matrix

Date: 2026-11-30

Stage: `evolve-r3-edge-case-and-recovery-matrix`

Worktree: `/Users/san/.gemini/antigravity/scratch/night-20261130/worktrees/ouroboros-fuzz-lab`

## Audit baseline

- The local fuzz-lab baseline was commit `1d71e308`, with 44 cloud adversarial and upstream snapshot tests passing before this round.
- `origin/main` was fetched at `35ce8911`. The fuzz-lab history and `origin/main` have no common merge base, so the full tree comparison was inspected as a tree diff and the local snapshot history remained the implementation baseline.
- PR #3129 was rechecked as Draft with its new Python 3.12, Windows sandbox, and Claude SDK jobs passing. The prior Windows failure log from run `46311664418` reports a sandbox probe timeout.
- PR #3130 was rechecked as Draft with fresh Python 3.12 and Windows jobs pending while its other listed checks passed.

## Findings and fixes

### F1 — a crash after the side effect could replay a step

The old execution sequence was load, run, append a checkpoint, and save. A worker killed after the shell changed the workspace but before the final save had no durable indication that execution had started. Restarting the driver therefore ran the same command again.

Both snapshot copies now persist `active_step` and fsync the state before starting the shell. The default restart path raises an uncertain-outcome error and leaves the marker in place. A caller that has inspected the workspace can opt into `retry_interrupted=True`. Verification records the interrupted index and cannot pass while the marker exists.

Evidence includes a simulated disconnect regression and a real POSIX subprocess fixture. The fixture writes `x`, stops the command process, kills the worker, and then proves a restarted driver refuses to execute the step again. The counter remains exactly `x` and no checkpoint is fabricated.

### F2 — import and execution did not share a transaction boundary

`import_bundle()` could write state and apply a patch while another process entered `CloudDriver.next()`. The resulting checkpoint and imported state could describe different runs.

Import now uses `CloudStateStore(destination).lock()` for the complete read, validation, patch, target replacement, schema re-read, and rollback sequence. A regression blocks bootstrap replacement while a concurrent step attempts to start. The step remains blocked and returns `None` only after the imported empty plan is installed.

### F3 — rename durability stopped before the directory entry

The state file contents and temporary file were fsynced, but the parent directory was not synced after `os.replace`. A power failure could therefore lose the new directory entry even though the write returned successfully.

POSIX state saves now fsync the state directory after replacement. The test records a file descriptor for the state payload and a directory descriptor for the rename. Windows keeps the existing platform branch because this implementation does not expose directory fsync through `msvcrt`.

### F4 — malformed persisted values were coerced into valid state

`CloudState.from_dict()` converted versions with `int()` and accepted blank plan commands from hand-edited or corrupted JSON. The parser now accepts only version 1, non-empty plan commands, and an active-step marker that matches `next_step` and the planned command.

## Verification evidence

```text
49 passed in 3.45s
Ruff: All checks passed
py_compile: passed
snapshot driver/state/bundle copies: byte-for-byte identical
verify benchmark: 384 iterations, 1.736s, 128 receipts, 34,495-byte state, 290,783-byte tracemalloc peak
```

The deterministic acceptance command was run after the final report update and exited 0. `git diff --check` passed after removing historical trailing whitespace from the existing verification entries.

## Remaining limits

The fsync regression verifies the durability protocol without simulating a physical power cut. No paid VM/provider execution was available in this worktree. Draft PR #3133 initially failed its issue-link gate because the no-issue exemption label was absent. The label was added and the check rerun. The local fuzz-lab history still cannot safely fast-forward either existing production PR head, so no existing PR branch was force-pushed or merged.
