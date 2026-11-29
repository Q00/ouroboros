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

## Empirical checks

- `uv run pytest tests/unit/cloud tests/unit/cli/test_cli_telemetry.py -q` —
  **31 passed**.
- `uv run pytest tests/ -k 'cloud' -q` — **36 passed, 8 skipped**.
- `python3 scripts/check-module-size.py --baseline-ref origin/main` — **OK**.
- `uv run ruff format --check src/ tests/` — **OK**.
- `uv run ruff check src/ tests/` — **OK**.
- `uv run mypy src/ouroboros` — **OK**.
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
declared execution contract and is left as a separate, explicitly owned
follow-up rather than silently widening this PR.
