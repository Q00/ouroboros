# Round 3 runtime verification state

## Goal
- Prove crash, disconnect, restart, cancellation, and malformed-response behavior for the VM personal-agent runtime.
- Keep Draft PR #3130 open and preserve the explicit live Grokbot unverified boundary.

## Constraints
- Work only in `/home/lee3q/work/night-20261130/worktrees/ouroboros-grok-vm`.
- Never merge a PR or add credentials.
- Required focused gate must exit 0 before completion.

## Confirmed facts
- Branch: `feat/personal-agent-vm-runtime-20261130`.
- Baseline focused suite before Round 3: 74 passed.
- Round-3 pre-fix probes reproduced three issues: cancellation left `running`, corrupt JSON lookup returned `None`, and content-only MCP returned `VMTransportError`.
- Round-3 focused runtime tests after fixes: 45 passed.
- `python3 scripts/check-module-size.py --baseline-ref origin/main` passed before Round 3.

## Round-3 changes
- Persist a recovery receipt when an external task cancellation interrupts a VM call, then re-raise cancellation.
- Fail closed when `JsonVMReceiptStore.find()` encounters a malformed final receipt file.
- Parse standard MCP text content as JSON payload or bounded command output.
- Add regression tests for all three cases and parametrized content variants.

## Next actions
- Run focused pytest, Ruff format check, Ruff lint, MyPy, and module-size gate.
- Append final evidence and update PR #3130 body with verified and simulated boundaries.
- Commit and push the branch, then inspect the refreshed draft checks.
