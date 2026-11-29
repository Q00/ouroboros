# Round 5 CI gate and regression-fortress audit

Date: 2026-11-30  
Stage: `evolve-r5-ci-gate-and-regression-fortress`  
Baseline: `origin/main` at `35ce8911`  
Head under audit: `72d4ee96`

## Scope and live CI

The complete fuzz-lab diff was reviewed against `origin/main`. Draft PR #3133 was checked with `gh pr checks`; all listed required checks were passing at the audit start. PR #3129 and PR #3130 were also queried for their current check state. No PR was merged.

The local snapshot suite before the Round 5 changes passed 54 tests. The audit covered the cloud bundle writer/import validator, cloud plan input boundary, shared child-process recursion guard, and the runtime watchdog's async event path.

## Findings reproduced

1. **Bundle export followed a final symlink.** `Path.resolve()` converted a caller-supplied bundle path into its target before the writer opened it. Reproduction showed an export could truncate a pre-existing file outside the requested path.
2. **Manifest sizes used numeric equality instead of integer typing.** A floating-point size such as `1.0` was accepted when it compared equal to the payload length, weakening the manifest schema and allowing malformed metadata through validation.
3. **Concurrent watchdog checks could duplicate cancellation events.** Two tasks could both pass the in-memory fired check while the first append was awaiting I/O, then append two terminal events for one session.
4. **The child environment hook could reset recursion depth.** A post-build hook ran after the depth value was written, so a hook that assigned a negative or lower depth could reopen nested spawning.
5. **The cloud plan API treated a string as an iterable of commands.** `plan("true")` became four one-character steps instead of failing at the input boundary.

## Changes and evidence

- Both cloud bundle snapshots now preserve the final destination component, reject symlink/non-regular destinations, write through an fsynced temporary file, atomically replace the destination, fsync the parent directory, reject negative archive sizes, and require strictly typed hexadecimal checksums and integer sizes.
- Both child-environment snapshots apply backend hooks before restoring the accepted recursion depth.
- Both cloud driver snapshots require a list for `plan()` input.
- Both watchdog snapshots serialize `check()` calls with an async lock. The copied `ouroboros.events` model was added so the snapshot watchdog has its declared dependency during independent import and regression testing.
- `fuzz_tests/test_round5_ci_gate.py` adds seven regressions for symlink target preservation, manifest type confusion, negative member metadata, plan input, recursion-guard reset, watchdog concurrency, and state serialization.

## Verification commands

```text
PYTHONPATH="$PWD/snapshot" uv run --no-sync pytest -q fuzz_tests/test_round5_ci_gate.py
7 passed

PYTHONPATH="$PWD/snapshot" uv run --no-sync pytest -q \
  fuzz_tests/test_cloud_runtime_adversarial.py \
  fuzz_tests/test_upstream_cloud_runtime_snapshot.py \
  fuzz_tests/test_round4_runtime_audit.py \
  fuzz_tests/test_round5_ci_gate.py
<record final result here>

PYTHONPATH="$PWD/snapshot" uv run --no-sync python -m compileall -q fuzz_tests snapshot
PYTHONPATH="$PWD/snapshot" uv run --no-sync ruff check fuzz_tests snapshot/ouroboros snapshot/cloud-v1 snapshot/runtime-v1
```

The two cloud snapshots and the two runtime snapshots were compared after the fixes; intentional package-wrapper differences remain documented in the snapshot layout. The deterministic acceptance command was run as the final gate:

```text
test -s CI_AND_FUZZ_REPORT.md && \
test -s /Users/san/.gemini/antigravity/scratch/night-20261130/logs/live-feedback-task2-chatgpt-work-cloud-runtime.md
```

Physical power loss, paid provider execution, and a Windows host were not exercised by this local round.
