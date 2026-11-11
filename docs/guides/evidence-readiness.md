# Evidence-based MCP interview readiness

New MCP interviews default to a persisted evidence policy and explicit V1
approval. Existing saved sessions without the policy retain legacy behavior;
`readiness_mode="legacy"` at creation supports clients using the historical
workflow. CLI, PM, auto authoring and MCP-unavailable skill fallbacks are not
converted by this change. Legacy injected engine implementations without the
creation-policy parameter retain their existing policy; an explicit evidence
request is rejected until that engine supports it. Native engines persist the
new policy atomically from their first write. Once a provisional result is presented, omission and
force cannot bypass confirmation. Optional model/workflow choices remain the
user's decision.

No specialist training is required by the
rubric, though the existing Seed generation backend may require a model. It
assesses the current saved transcript on every call; a historical score or
completed flag is not proof of readiness.

## Present and confirm a concrete result first

Before assessment, the model synthesizes a concrete provisional minimum V1
from the interview and prospective Seed. Use an appropriate form: a textual
screen/experience, CLI/API inputs and outputs, document example, or automation
trigger/result. Users need no domain expertise and need not select research
alternatives. Explain helpful options without forcing them. Check feasibility
and minimum scope against known code, dependencies and constraints, and report
unknowns without requiring a trained judge.

On a saved session, send `provisional_result` to `ouroboros_interview`:

```json
{
  "picture": "Input: Food,10. Output: Category | Total / Food | 10 / Total | 10",
  "user_statements": ["Create a report."],
  "acceptance_criteria": ["The report includes a totals table."],
  "model_assumptions": ["A text table is sufficient for the first version."],
  "unresolved": [],
  "feasibility_basis": "Summing supplied records needs no external service; actual input access remains unverified.",
  "minimum_scope_basis": "One table and total cover the stated check; a chart is unnecessary for V1."
}
```

Show the returned exact content, notice and version to the user. Saved records
include a content digest and transcript fingerprint. User statements must cite
saved user text; assumptions are proposals. Ask for approval, correction,
rejection or uncertainty. Approval confirms scope only, not feasibility,
omitted requirements, usability or success. For approval, request an explicit
`approve v1` (also `승인 v1`) and forward the verbatim answer with
`result_response={"version":1,"decision":"approve"}` in a later call. Never
translate a generic yes, done, silence or model answer into that token. Freeform
corrections/rejection/uncertainty use decision `correct`, `reject` or `unknown`
and preserve the exact `answer`. Missing response means pending review.

Clarifications after an answered round require the exact follow-up `last_question`,
matching the existing answer gate. Version-bound corrections already identify
the reviewed question; run the skill Refine gate before forwarding them.

Corrections enter the transcript and require revised synthesis and fresh
approval. Previous proposals and responses remain in the session JSON. Later
transcript changes invalidate approval. Consequential unresolved decisions block
readiness even after approval; revise after resolving them. Resume shows stored
review state without claiming score-derived readiness. Seed generation receives
the approved scope and keeps the exact record in constraints. Caller-provided
content still requires semantic review; these checks cannot authenticate human
identity or prove that a model's feasibility assessment is correct.

The interviewer should help the user explore relevant options when useful,
then offer a chance to state the intended outcome in their own words. Do not
claim the user approved a model's inference. The caller supplies a judgment,
its reasoning, exact supporting quotes, uncertainties and the caller's report
of whether that chance was offered and taken. A user may decline to restate.
The two restatement fields are caller reports, not independently verified facts
or approval. Quote checks establish provenance, not whether a quote is a true,
complete or semantically sufficient requirement; the user and reviewer must
check meaning, contradictions and omissions.

Call `ouroboros_interview` with `session_id`, an explicit user `answer` of
`done`, and an `evidence_readiness` object of this shape:

```json
{
  "judgment": "ready",
  "rationale": "The user's goal and observable check are stated.",
  "evidence": [
    {"section": "goal", "source": "initial_context", "quote": "Create a report."},
    {"section": "acceptance_criterion", "source": "round", "round_number": 1,
     "quote": "The report includes a totals table."}
  ],
  "uncertainties": [{"description": "Delivery format is undecided.", "blocking": false}],
  "restatement_offered": true,
  "restatement_taken": false,
  "model_inferences": ["A spreadsheet might be useful, but was not selected."]
}
```

Replace quotes and round numbers with the actual session. Use `constraint` for
other directly stated requirements. `source=round` accepts only user-provenance
answers, not observations, assumptions, or relayed facts. `judgment` is one of
`ready`, `not_ready`, or `unable_to_assess`. The returned outcome includes
supporting evidence, blockers, and unresolved uncertainties. A missing or
invalid assessment is unable to assess; a blocking uncertainty, unverified
quote, missing goal/criterion, absent restatement opportunity, or existing
requirement-promotion safeguard prevents ready. A nonblocking uncertainty is
still reported. A ready assessment must be submitted on two explicit `done`
turns with the same transcript and assessment to retain the existing stability
check. A changed transcript or assessment restarts it. The assessment is persisted for sessions with a provisional result and rechecked
at Seed generation. An old completion flag cannot replace current approval.

After closure, call `ouroboros_generate_seed` with the same `session_id` and
`evidence_readiness` object, plus the usual client gate acknowledgments if
applicable. The server reassesses the saved transcript and keeps existing
initial-context and requirement-promotion checks; `force` does not override a
failed evidence assessment. The existing client-gate policy still applies.
Confirmed evidence sessions can generate a Seed with no numeric measurement.
No scorer is invoked to fill metadata: an unmeasured score is null. Corrections
invalidate current scoring but retain an actual historical measurement and its
transcript fingerprint, labeled as metadata rather than readiness evidence.

This rubric can disagree with another assessor or miss a false-ready case: it
cannot establish human understanding, verify that a check is actually
observable, or prove that no unstated requirement exists. A model-generated
judgment is an inference, not human validation or a universal measure of
ambiguity. Legacy CLI/PM/auto and saved legacy MCP sessions retain their
existing policies; new MCP sessions persist evidence policy even when later
calls omit the option.

Reviewed plugin sessions are finalized deterministically by the server, with the
exact approved picture as goal and approved criteria as acceptance criteria.
Historical proposals without explicit criteria remain readable; when their
criteria cannot be found in the approved picture or statements, present a new
version for approval. Unmeasured metadata is JSON/YAML null; legacy numeric
metadata remains readable and never substitutes for confirmation. Reviewed subprocess
Seed generation uses the same server-owned builder; LLM extraction cannot
replace approved criteria or promote unapproved suggestions.
