# Round 4 runtime verification state

## Goal
- Prove crash, disconnect, restart, cancellation, malformed-response, path, idempotency, and exit-status behavior for the VM personal-agent runtime.
- Keep Draft PR #3130 open and preserve the explicit live Grokbot unverified boundary.

## Constraints
- Work only in `/home/lee3q/work/night-20261130/worktrees/ouroboros-grok-vm`.
- Never merge a PR or add credentials.
- Required focused gate must exit 0 before completion.

## Confirmed facts
- Branch: `feat/personal-agent-vm-runtime-20261130`.
- Round-4 pre-fix probes reproduced three issues: overlapping host/VM roots doubled an absolute host path, blank idempotency keys were accepted, and `completed` with exit code 7 was recorded as success.
- Round-4 focused suite after fixes: 83 passed.
- Full Ruff format, Ruff lint, MyPy, module-size, focused acceptance, and touched-path lint gates passed after Round 4.
- Draft PR #3130 remains open and must stay unmerged.
- Remote PR checks for implementation commit `97544129` all passed, including Python 3.12 and Windows sandbox.

## Round-4 changes
- Preserve absolute host paths when host and VM roots overlap, while retaining resolved VM containment checks.
- Reject blank or NUL-containing explicit idempotency keys before receipt correlation.
- Convert completed nonzero exit codes into failed terminal receipts with explicit error evidence.
- Remove the scratch root `STATUS.md` file.
- Add regression tests for all three audit findings.

## Next actions
- No implementation action remains. Keep PR #3130 in Draft state for maintainer review.
