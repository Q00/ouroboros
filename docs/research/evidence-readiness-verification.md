# Evidence readiness: deterministic verification record

This record covers the opt-in MCP path in `docs/guides/evidence-readiness.md`.
The evaluation harness is pytest: the case inputs and assertions are in
`tests/unit/bigbang/test_evidence_readiness.py` and
`tests/unit/mcp/tools/test_evidence_readiness_flow.py`. The latter exercises
actual handlers, persistence and the plugin dispatch boundary; it uses a mock
at the model-backed dispatch boundary, so a dispatched Seed is not a live
model-generated Seed. The generator test checks that a high-score ready case
reaches extraction and a low-score non-ready case cannot reach extraction,
even with `force`, using a deliberate offline provider failure as the marker.

On this machine the following exact command ran with the existing source
worktree's virtual environment and this worktree on `PYTHONPATH`:

```sh
PYTHONPATH=src /home/lee3q/.ouroboros/worktrees/ouroboros-readme-proposal-20261105/auto_51d353a9c140/.venv/bin/python -m pytest tests/unit/bigbang/test_evidence_readiness.py tests/unit/mcp/tools/test_evidence_readiness_flow.py tests/unit/mcp/tools/test_generate_seed_force_flag.py tests/unit/mcp/tools/test_interview_done_streak.py tests/unit/mcp/tools/test_interview_completion_signal_prefix_guard.py tests/unit/bigbang/test_seed_generator.py -q
```

Result: **435 passed**. The same readiness assessment was also run twice within
a test with equal output, including after a session JSON round trip. Cases cover
scores 0, 0.2, 0.21 and 0.99, absent score, missing/invalid assessment, asserted
uncertainty, user versus assumption provenance, unsupported quote, context
summary safeguard, and stable versus changed closure evidence. Existing force,
completion signal and generator tests exercise legacy compatibility.

The adversarial case `test_known_false_ready_when_quote_omits_negation` is a
**known false-ready**: an actual substring is selected from an answer that
negates it. The rubric verifies source membership, not entailment or whether
the chosen quote is representative. This test documents the failure, not a
successful semantic validation. The deterministic cases do not estimate a
false-ready rate; no independent human validation, live model trials,
inter-rater disagreement study, or reproducibility study across models was
performed. The caller's restatement flags are unverified reports. These limits
make the path an experimental decision aid and require human review.

Other local checks:

```sh
PYTHONPATH=src /home/lee3q/.ouroboros/worktrees/ouroboros-readme-proposal-20261105/auto_51d353a9c140/.venv/bin/mypy src/ouroboros
python scripts/check-module-size.py
/home/lee3q/.ouroboros/worktrees/ouroboros-readme-proposal-20261105/auto_51d353a9c140/.venv/bin/ruff check src/ouroboros/bigbang/evidence_readiness.py src/ouroboros/bigbang/interview.py src/ouroboros/bigbang/seed_generator.py src/ouroboros/mcp/tools/authoring_handlers.py src/ouroboros/mcp/tools/evidence_completion.py src/ouroboros/mcp/tools/interview_completion_signal.py src/ouroboros/mcp/tools/subagent.py tests/unit/bigbang/test_evidence_readiness.py tests/unit/mcp/tools/test_evidence_readiness_flow.py
```

Mypy passed for 757 source files, module size passed, and targeted Ruff passed.
The first `uv run --no-sync pytest ...` attempt failed because this worktree's
new empty virtual environment did not contain pytest; the command above uses an
existing environment without installing dependencies. An initial score fixture
failed because recording an answer intentionally clears the score; it was fixed
to set the persisted score after recording. A later legacy force-description
test exposed an actual wording regression; the description was corrected and
the final run passed. No failure was attributed to an evaluator without diagnosis.


## Continuation verification (supersedes protocol assumptions above)

The 435-test record above belongs to the earlier attempt. In this execution the
referenced environment fails `import mcp`; those historical results are not
assumed to pass now. An existing environment at
`/home/lee3q/work/repos/Q00/ouroboros-issue/.venv` has Python 3.13, pytest, mcp
and LiteLLM. With `PYTHONPATH=src`, imports resolve to this isolated worktree.
No install or environment/configuration mutation was used. `uv run --no-sync`
warns about this checkout's Python 3.14 preference; `pyproject.toml` permits
Python >=3.12 and the contributor guide permits Python 3.13 for LiteLLM.

The former restatement-only decision is now insufficient: a version-bound
provisional result and explicit user scope response are required. The earlier
known negation case now checks that transcript mutation invalidates approval;
quote membership itself still cannot establish entailment. The proposal's
feasibility/minimum-scope rationale is a model claim, not an independent proof.
An authenticated user interface remains the trusted source of forwarded text.

New tests in `tests/unit/mcp/tools/test_provisional_result.py` exercise real
handler calls and session JSON for exact presentation, explicit approval,
correction/rejection/uncertainty, version mismatch, stale transcript, consequential
unresolved decisions, synthetic/nonapproval markers, legacy defaults, invalid
or corrupt input, persistence failure and stale concurrent writers. They also
check generation context, reference-aware Seed outputs and preservation of
historical score metadata after correction. All approvals in tests are synthetic;
actual feedback is tracked separately in `provisional-v1-review.md`.

Independent static review used gpt-6.1-sol and found three integration gaps:
reference-aware scope omission, lost correction metadata and omitted reference/
confusion context. Their fixes are included in the focused regression cases.
No live hosted model generation, specialist comparison experiment, training,
physical-device check or real user comprehension study is claimed.

Final commands/results are recorded after execution in STATE.md and the final
receipt; a running suite is not a passing suite. The whole-project test command
was started with a single pytest worker and no dependency synchronization.


### Observed broad-suite failures in this execution

- `PYTHONPATH=src UV_PROJECT_ENVIRONMENT=/home/lee3q/work/repos/Q00/ouroboros-issue/.venv UV_NO_SYNC=1 UV_OFFLINE=1 uv run pytest tests/ -x -q`:
  **1 failed, 2463 passed, 17 skipped, 1 xfailed** in 478.19 seconds.
  Failure: `tests/unit/auto/test_seed_preflight.py::test_preflight_uses_actual_optional_host_environment[SHELL]`.
  `env -u SHELL sh -c 'printf "SHELL=%s\n" "$SHELL"; test -n "$SHELL"'`
  prints `SHELL=/usr/bin/bash` and succeeds. The preflight rejects the absent
  environment variable while this host's sh initializes it. Both that test and
  `src/ouroboros/auto/seed_preflight.py` are unchanged from HEAD. No shell or
  installation changes were made to conceal this host-dependent mismatch.
- Whole `tests/unit/bigbang/ tests/unit/mcp/tools/` run: **1 failed, 1759 passed**
  in 69.32 seconds, at
  `test_evaluate_ralph_chaining.py::test_real_rejection_to_ralph_completes_generation_two`.
  A single-test replay fails too (12.12 seconds). Its 200 x 0.01s polling limit
  expires while unchanged drift measurement calls the installed Claude CLI
  (logged `sdk_absent_using_cli`); teardown then reports cancelled jobs and
  closing EventStore writes. This is an attempted live backend call in an
  unrelated existing test, not a controlled live readiness validation. Evolution,
  Ralph handler, drift and test sources were confirmed unchanged from HEAD.

An intermediate focused run caught a real regression from this change:
parsing every previous file as JSON altered legacy writer replacement/error
behavior for an existing non-JSON file. The revision helper now retains legacy
behavior for such files while keeping opted-in reviews protected. Existing
atomic-write/owner-mode tests and the final focused regression cover that fix.
A malformed assessment assignment was also hardened so invalid raw input cannot
produce an unreadable saved session. Broad failures are reported separately;
the focused suite is not represented as the full project suite.


### Final successful verification

- Entire bigbang and interview/generate_seed/evidence/provisional/subagent test
  selection: **1551 passed** in 39.05 seconds. After adding two additional
  generation/metadata cases, their fixture initially used a stale extraction
  template and wrong response-copy API. It now uses the current generator test
  helper. The final full provisional suite below includes both repaired cases.
- `PYTHONPATH=src /home/lee3q/work/repos/Q00/ouroboros-issue/.venv/bin/python -m pytest tests/unit/mcp/tools/test_provisional_result.py -q`:
  **37 passed** in 2.26 seconds. This is the final V1 feature suite, not 37
  additional independent cases beyond the larger selection.
- `PYTHONPATH=src /home/lee3q/work/repos/Q00/ouroboros-issue/.venv/bin/mypy src/ouroboros`:
  **success, 761 source files**.
- Targeted Ruff lint and format checks passed for all 14 changed Python files;
  the final fixture's imports/format were rechecked when repaired.
- `git diff --check && python scripts/check-module-size.py`: **passed**, 760
  checked modules, cap 2000, unchanged grandfather list.
- Initial SHA-256 values for untouched pre-existing provenance documentation,
  completion-signal guard and readiness cases fixture were rechecked equal.

Actual user review remains pending; no real approval, completed production
interview or live model-generated readiness Seed is claimed. Git remains local,
uncommitted, on the original Ralph branch at 2730afe3; no remote writes occurred.
