# Round 6 real-runtime journey and failure-recovery audit

Date: 2026-11-30
Stage: `evolve-r6-real-runtime-e2e-simulation`
Baseline: `origin/main` at `35ce8911`
Audit branch: `feat/ouroboros-fuzz-lab-r3-20261130`

## Audit scope

The branch diff was reviewed against `origin/main`. Draft PR #3133 was checked with `gh pr checks` before local changes, and all listed required checks were passing. The existing fuzz suite passed 61 tests before Round 6 changes. Scoped Ruff, bytecode compilation, and `git diff --check` passed for the baseline snapshot.

The audit exercised a complete local cloud journey with a failed step, a replanned recovery, evidence recording, deterministic bundle export, bundle import, and verification in the destination workspace. It also launched a real confined child through the detected `sandbox_exec` backend.

## Findings reproduced and resolved

1. **Bundle export could create an artifact that its importer must reject.** `_write_deterministic_tar()` accepted an execution patch larger than `_MAX_MEMBER_SIZE`. The export succeeded, while the importer rejected that patch member during validation. A regression injects an oversized Git patch and proves export fails before creating the destination artifact. Both cloud snapshots now reject every oversized generated member.

2. **Persisted evidence could name a step outside the plan.** `CloudState.from_dict()` checked evidence type and non-negative integer shape but accepted `step: 99` for a one-step plan. The state boundary now rejects future and unknown step indexes, matching `CloudDriver.record_evidence()`. The original state bytes remain untouched after rejection.

3. **Malformed sandbox probe reports escaped the fail-closed path.** `_matrix_confines()` assumed `outside`, `inside`, and `unchanged` had the probe output shape. A malformed report raised `AttributeError` instead of returning an unavailable backend result. A shape validator now returns `False` for malformed reports, allowing backend selection to fail closed.

4. **Cloud steps assumed a POSIX shell path.** `_run_shell_command()` hard-coded `/bin/sh`, so the captured cloud driver could not start a step on Windows. The driver now selects `COMSPEC` with `cmd.exe /d /s /c` on Windows and retains `/bin/sh -c` on POSIX. A direct regression covers the Windows command vector without requiring a Windows host.

## End-to-end evidence

- The recovery journey ran `false`, observed a non-zero result and failed verification, replanned the workspace, ran a successful step, recorded step-scoped evidence, verified successfully, exported a bundle, imported it into a new workspace, and verified the imported state. The source result was `recovered`.
- The live confined-child test selected `sandbox_exec`, wrote `inside.txt` beneath the declared writable root, received `PermissionError` for an outside write, and left the outside directory unchanged.
- The targeted Round 6 suite passed `6 passed in 0.48s`.
- The complete snapshot fuzz suite passed `67 passed in 4.30s`.
- Scoped Ruff format/check, `python -m compileall -q fuzz_tests snapshot`, and `git diff --check` passed after the fixes.

## Limits

This round did not execute a Windows host, a physical power loss, or a paid provider run. The live sandbox evidence is from the local macOS `sandbox_exec` backend. GitHub checks were observed before the Round 6 push and require a fresh post-push check poll.
