# Round 2 empirical scale and latency verification

Date 2026-11-30

Stage `evolve-r2-empirical-scale-and-latency`

Worktree `/Users/san/.gemini/antigravity/scratch/night-20261130/worktrees/ouroboros-fuzz-lab`

## Audit baseline

The fuzz-lab baseline was `ab19903` with 38 tests passing before this round. The local repository had no remote ref at the start of the round. `origin/main` was fetched from `Q00/ouroboros` for comparison and has no merge-base with the independent fuzz-lab history. The meaningful local comparison is therefore against the fuzz-lab initialization commit `a04bcd7` and the Round 1 report.

PR #3129 remains open and Draft. At the final live check in this round, `Runtime sandbox (Windows)` was failed in run `46311664418` and `Test Python 3.12` was still in progress. GitHub did not expose the failed job log while the run was active. PR #3130 was open and Draft with all listed checks passing, including Python 3.12 and Windows sandbox. The local fuzz-lab changes were not claimed as the cause of either live result.

## Concrete findings and fixes

### F1  Vacuous verification

`verify()` could return true for an initialized driver and for `plan([])`. It also treated whitespace-only strings as evidence. The completion predicate now requires a non-empty plan, at least one checkpoint, successful checkpoints, and non-blank evidence for every planned step. Non-finite JSON evidence is rejected before it reaches state storage.

Regression coverage is in `test_verify_rejects_vacuous_runs_and_whitespace_evidence` and `test_evidence_rejects_nonfinite_json_values`.

### F2  Verification receipt growth

Every repeated `verify()` call appended another full receipt to the persistent state. A 384-call run therefore grew the state without changing the result. Receipt history is now bounded to the latest 128 entries.

The regression `test_repeated_verify_keeps_receipts_bounded` runs 384 successful verifications and asserts exactly 128 retained receipts. The measured run completed in 1.597 seconds with 30,544 bytes of state, `tracemalloc` current memory of 17,547 bytes, and a 272,202-byte peak.

### F3  Unbounded step output capture

`subprocess.run(capture_output=True)` retained all stdout and stderr in memory before state serialization. A step that emitted 3,000,000 bytes could therefore inflate both process memory and the checkpoint file. Step execution now drains both pipes concurrently and retains at most 1 MiB per stream, adding an explicit truncation marker when the limit is exceeded.

`test_step_output_is_bounded_without_blocking_large_producer` emits 3,000,000 bytes and passes with a retained output of 1,048,616 bytes. The resulting state was 1,049,218 bytes.

### F4  Export and execution race

Bundle export read state and generated its Git patch without the workspace lock. A concurrent `next()` could therefore produce a bundle whose state snapshot and patch represented different moments. Export now holds the same workspace lock across state capture, patch generation, manifest construction, and tar writing.

`test_bundle_export_serializes_against_step_execution` pauses patch generation and proves that a concurrent step remains blocked until export releases the lock.

## Concurrency evidence

The existing two-process duplicate-side-effect regression passed. The new `test_concurrent_next_stress_assigns_each_step_once` starts eight Python processes against eight planned shell steps. The final counter was `01234567`, checkpoints covered indices 0 through 7 exactly once, and `next_step` was 8. The two concurrency tests completed in 0.93 seconds, with the eight-process test taking 0.45 seconds.

## Verification commands and results

```text
PYTHONPATH="$PWD/snapshot" uv run --no-project --python 3.14 --with pytest --with ruff python -m pytest -q fuzz_tests/test_cloud_runtime_adversarial.py fuzz_tests/test_upstream_cloud_runtime_snapshot.py
44 passed in 3.13s

PYTHONPATH="$PWD/snapshot" uv run --no-project --python 3.14 --with pytest --with ruff ruff check fuzz_tests/test_cloud_runtime_adversarial.py fuzz_tests/test_upstream_cloud_runtime_snapshot.py snapshot/ouroboros/cloud/driver.py snapshot/ouroboros/cloud/state.py snapshot/ouroboros/cloud/bundle.py --ignore TRY004
All checks passed

python3 -m py_compile snapshot/cloud-v1/driver.py snapshot/cloud-v1/state.py snapshot/cloud-v1/bundle.py snapshot/ouroboros/cloud/driver.py snapshot/ouroboros/cloud/state.py snapshot/ouroboros/cloud/bundle.py
passed
```

The deterministic acceptance command was also run after the documentation update and passed. The required live-feedback file existed with 1,825 bytes. That external log was read but not modified because all task edits are confined to this worktree.

## Remaining verification limits

The local fuzz-lab history cannot produce an `origin/main...HEAD` diff because the histories are unrelated. The live PR checks are observations of the remote PR heads, not a claim that the fuzz-lab branch is their source branch. No PR was merged and no secret or credential was written.
