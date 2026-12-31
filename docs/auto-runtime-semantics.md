<!--
doc_metadata:
  runtime_scope: [all]
-->

# `ooo auto --runtime <backend>`: phase-by-phase semantics

This page documents what `--runtime` actually controls inside `ooo auto`. The
short version: **`--runtime` is the same value for both authoring and
run-handoff**, but the *delivery mechanism* differs by phase. Reading this
before reporting an "interview is too slow" issue saves a round-trip.

## Phase × backend matrix

| Phase | What runs | Where it runs | Knob that picks the path |
|---|---|---|---|
| `INTERVIEW` (`interview.start`, `interview.answer`, `interview.resume`) | Socratic question generation through `InterviewHandler` | **In-process** authoring handler (same Python process as `ooo auto`) | `--runtime` selects the backend the in-process handler talks to. There is **no plugin/subagent dispatch** for the first question, regardless of which backend you pick. |
| Expected-experience research (beside `INTERVIEW`, new work only) | One read-only agent session (`auto/expectations.py`) listing what a typical current product of the requested kind includes; the Seed carries it as `SourcedScope.expected_experience` | An agent runtime created **in-process** with the interview stage's backend, permission mode `default`, in an empty temporary directory; live web search where the backend offers it (Codex `web_search="live"`, Claude `WebSearch`/`WebFetch`) | `--runtime` (the interview backend). The smaller of `OUROBOROS_AUTO_EXPECTATIONS_TIMEOUT` (default 180 s) and the interview budget bounds the call. Set the variable to `0` to disable research. The pipeline also skips the call for existing code or host plugin dispatch. See [research outcomes](./events.md#autoexpectationsresearched). |
| `SEED_GENERATION` | `GenerateSeedHandler` | **In-process** authoring handler | Uses the interview backend, even when research is disabled. |
| `RUN` (handoff) | `StartExecuteSeedHandler` via `HandlerRunStarter` | Dispatches to the configured runtime; for `opencode` plugin mode this is a true subagent dispatch, for other runtimes this is the executor adapter that owns long-running execution | `--runtime` + (for opencode) `orchestrator.opencode_mode: plugin`, written by `ouroboros setup --opencode-mode plugin` |
| Completion pass (after `RUN`, before evaluation) | Code review, a headless-browser play of a static web app, a fix, a second review and play, one repair and a third play, then the played version a reviewer prefers (`orchestrator/completion_pass.py`); see [architecture](./architecture.md#phase-2-execution) | Inside the run job (`StartExecuteSeedHandler`), after `execution.terminal`, through `create_agent_runtime` with the run's backend; the play runs a Chromium-family browser on the host | The run's runtime and permission mode. Requires a completed run of a Seed with expected experience. Host plugin dispatch or a delegated tool set with no writing tool skips the pass. |

## What the flag does NOT mean

- `--runtime codex` does **not** mean "Codex picks up the entire pipeline as a single subagent task". The first interview question is still generated in-process by the authoring handler that talks to Codex. If the first call is slow, you see `interview.start timed out after <N>s` in the auto state — not a Codex subagent error.
- `--runtime` does **not** silently change between phases. Resume rejects a runtime mismatch (`resume runtime mismatch: session uses <X>, but --runtime <Y> was requested`).
- `--runtime` does **not** disable the Socratic interview for operational goals (PR URLs, merge intents). Task-class selection is independent of runtime selection: after Seed generation, `derive_domain_from_ledger()` in [`auto/domain_inference.py`](../src/ouroboros/auto/domain_inference.py) classifies the goal (see the post-generation step in [`auto/pipeline.py`](../src/ouroboros/auto/pipeline.py)); `auto/task_classes.py` is only the reference catalog — see #689.

## Reading a blocker through this lens

The `auto_78c98678de5d` incident (`auto-blocked-session.json` fixture) is a
canonical example. The state shows:

```
runtime_backend: codex
last_tool_name: interview.start
last_error: interview.start timed out after 60s for auto_78c98678de5d
```

Reading the table above, this is unambiguously an authoring-side timeout,
not a Codex run-handoff failure: phase `INTERVIEW`, tool `interview.start`,
delivered through the in-process authoring handler that talks to Codex. The
fixes for the incident split into:

- #686 — wire the durable interview-phase timeout (was hardcoded 60s).
- #687 — persist `interview_session_id` before the first question generation
  call returns, so a timeout still leaves a resumable handle.
- #688 — make `Resume:` vs `Retry:` truthful given that handle's presence.
- #689 — the proposed direct operational path was rejected; operational goals
  still go through the Socratic interview (see line 26). Separately, post-Seed
  task-class inference via `derive_domain_from_ledger()` is artifact-shape
  enrichment only — it selects one of the eight `TaskClass` shapes and applies
  default acceptance criteria (see [`auto/domain_inference.py`](../src/ouroboros/auto/domain_inference.py)
  and the post-generation step in [`auto/pipeline.py`](../src/ouroboros/auto/pipeline.py));
  it does not bypass authoring. Domain-specific operational workflows (e.g.
  GitHub PR operations) live in plugins outside `ooo auto`
  ([`docs/rfc/userlevel-plugins.md`](rfc/userlevel-plugins.md)).
- #690 (this doc) — make the meaning of `--runtime` legible so users do not
  expect `--runtime codex` to bypass the authoring handler.

## Pinning current behavior with tests

`tests/unit/auto/test_runtime_semantics.py` pins:

- `--runtime codex` (and any other backend) ends up persisted as
  `state.runtime_backend` and is used by **both** the authoring handler and
  the run-handoff dispatcher.
- Plugin/subagent dispatch in the run handoff is gated on opencode plugin
  mode (`should_dispatch_via_plugin`).

These tests are intentionally observation-grade — they document the current
contract so any future change to the dispatch table is a deliberate edit.
