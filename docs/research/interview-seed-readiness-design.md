# Interview-to-Seed readiness: research and design record

Research date: 2026-11-12. This record covers the default new MCP interview
`evidence_readiness` path described in
[the usage guide](../guides/evidence-readiness.md), not a migration of every
Ouroboros flow. The source map below was inspected in this worktree against
checkpoint `2730afe3bea6a171f7de156dc5269fb08c889f10` and its ongoing changes;
the checkpoint is a worktree checkpoint, not a claim about the upstream base.
See the work-provenance record for upstream verification. File paths and
function names are more durable than line numbers during concurrent edits.

## What the existing gates actually do

| Source | Behavior and relationship to this proposal |
| --- | --- |
| `src/ouroboros/bigbang/ambiguity.py`: `AmbiguityScore.is_ready_for_seed`, `qualifies_for_seed_completion` | Legacy overall score <= 0.20 is a Seed predicate; interview completion additionally requires per-dimension clarity floors (goal .75, constraints .65, success .70, brownfield context .60). The weighted score alone can hide a weak dimension. Unanswered non-initial rounds trigger a .21 score floor. Two qualifying completion signals are required. |
| `src/ouroboros/mcp/tools/authoring_handlers.py`: `_update_completion_candidate_streak`, completion-signal and generate-Seed handlers | Legacy MCP `done` checks stored or live score, floors and streak; it can decline completion if scoring fails. Automatic closure also uses the predicate. A special auto safe-default synthesis path can override the normal done-score requirement; this is not general evidence of human agreement. Client acceptance-guard and restatement acknowledgments are separate gates. |
| `src/ouroboros/bigbang/seed_generator.py`: `SeedGenerator.generate` | In legacy generation, <= .20 is enforced separately; explicit `force` bypasses that score gate, while initial-context and requirement-distillation/promotion checks still run. Evolution from reflect plus parent Seed is a separate path. In the evidence path the current evidence assessment replaces this numeric decision and `force` cannot override a failed assessment. |
| `src/ouroboros/cli/commands/init.py` | The CLI uses the combined score-and-floors predicate and offers continue, cancel, or explicit force generation. It is outside the MCP evidence MCP flow. |
| `src/ouroboros/bigbang/turn_planner.py`, `interview.py` and `pm_interview.py` | .25 activates a closer-oriented question strategy; PM also suppresses a companion question at that score. These are planning heuristics, not the .20 Seed-generation predicate. PM completion uses the combined predicate (`pm_handler.py` also checks it); PM is outside the MCP evidence flow. |
| `src/ouroboros/auto/interview_driver.py`, `auto/investigator.py`, `auto/grading.py`, `auto/adapters.py` | Auto has its own backend readiness check at .20 when a score is present, a ledger and finalization process, stagnation handling, and Seed QA. Auto grading's standalone high-score blocker is suppressed for `ledger_only`/`safe_default` closure and degraded paths; its other grading checks remain. Auto retains its separate authoring and grading policies; no auto-interface migration is claimed. |
| `src/ouroboros/bigbang/session_seed.py`, `src/ouroboros/core/seed.py` | The session-settled Seed path stamps .20 as metadata on an independently constructed Seed; the numeric metadata schema now accepts null for unmeasured readiness sessions; legacy numeric defaults remain compatible, not proof of measured clarity. Existing Seed metadata is not rewritten. |
| `src/ouroboros/config/models.py` | `ClarificationConfig.ambiguity_threshold` defaults to .20 and is validated. A search for `ambiguity_threshold` in `src` found its declaration but no source consumer by that name; the hard-coded constant above drives the inspected paths. Do not assume changing this setting changes the gate. |
| `skills/seed/SKILL.md`, `skills/evolve/SKILL.md`, `skills/setup/SKILL.md` | These describe legacy numeric behavior; the opt-in instructions have a narrower scope. Documentation and prompts may still mention the score; they do not establish that every call uses the new path. |

The scorer's missing-response floor and component floors are numeric legacy
safeguards. The opt-in decision does not apply those numeric predicates;
instead it checks attributed goal and acceptance-criterion evidence, reported
blocking uncertainty, a restatement opportunity, and existing initial-context
and requirement-promotion safeguards. It retains a two-signal stability check
over the same transcript and assessment. These are different checks, not a
proof of equivalent semantic protection. In particular, quote matching cannot
reliably identify a contradictory or misleading excerpt. Unrelated legacy
paths and their safeguards are retained rather than globally disabled.

## Evidence and choice

The following are primary research papers; their results are about the stated
datasets and tasks, not validation of this interview process.

- Zheng et al., [Judging LLM-as-a-Judge with MT-Bench and Chatbot Arena](https://arxiv.org/abs/2306.05685) (2023): judge agreement can be useful but position, verbosity and self-enhancement biases and limited reasoning matter. A judge's verdict should be inspectable and contestable.
- Liu et al., [G-Eval](https://aclanthology.org/2023.emnlp-main.153/) (2023): explicit criteria and form filling are a feasible existing-model evaluation workflow. Their summarization and dialogue findings do not establish accuracy on interview readiness.
- Hashemi et al., [LLM-Rubric](https://aclanthology.org/2024.acl-long.745/) (2024): multiple rubric dimensions and calibration with human annotations help characterize judgments, but humans and models can disagree. Their calibrated method trains a small model; it is a research alternative, not a requirement here.
- Shi et al., [Towards a Human-in-the-Loop Framework for Reliable Patch Evaluation](https://arxiv.org/abs/2511.10865) (2025): a human reviews and optionally refines an LLM-generated per-bug rubric before judging patches. Agreement was weaker on the full dataset including disputed cases than on unanimous cases. This supports explicit human review and disagreement reporting, not a claim that the same result transfers to interview readiness.
- Kim et al., [Prometheus](https://arxiv.org/abs/2310.08491) (2023/2024): a specialized open evaluator trained on rubric data is another option. Reported results with reference materials and selected benchmarks cannot establish performance for this task; downloading or running a specialist can cost substantial local compute.
- Shi et al., [Judging the Judges: A Systematic Study of Position Bias](https://arxiv.org/abs/2406.07791) (2024), and Haldar and Hockenmaier, [Rating Roulette](https://aclanthology.org/2025.findings-emnlp.1361/) (2025): judge behavior varies by ordering, task, model and repeated runs. Repeatability and accuracy are different properties.
- Ferrari, Spoletini and Debnath, [How do requirements evolve during elicitation?](https://link.springer.com/article/10.1007/s00766-022-00383-7) (2022): an empirical interview study found substantial co-creation by analysts and stakeholders. Treat proposed options as proposals, preserve the stakeholder's own words, and do not turn an analyst's inference into a commitment.

The searches `"GF as a judge" LLM`, `"GF-as-a-judge"`, `"GF" "as a judge" language model evaluation`, and `"GF judge" language model judge` did not identify an authoritative method with that exact name. [G-Eval](https://aclanthology.org/2023.emnlp-main.153/) is a real, differently named form-filling method; `GF` could mean many things. Whether the original reference meant G-Eval, a model abbreviation such as Gemini Flash, or something else remains unresolved. No identity is assumed and no selection depends on it.

| Alternative | Benefit and cost | Reversibility / decision |
| --- | --- | --- |
| Existing model or human caller supplies a structured evidence judgment; deterministic code checks provenance and blockers | No new training or paid model is required for assessment. Evidence, uncertainty and abstention are visible, but a caller can be wrong or incomplete. Existing Seed generation may still need a model. | **Proposed experimental path**, explicitly opt in per request. Omit the object to return to legacy behavior; preserve old sessions and metadata. |
| Dedicated trained judge, e.g. Prometheus | Potentially useful targeted evaluator, but adds model selection, compute, versioning and domain transfer concerns; benchmark correlation is not evidence of this task's validity. | Optional future comparison, not installed or trained here. |
| Human-only assessment | Direct context and stakeholder agency, but time cost and human disagreement remain; a reviewer cannot automatically know another person's intended outcome. | Can supply or challenge the same structured record. No human validation is claimed in this work. |
| Retain the legacy numeric gate | Existing behavior and compatibility; compact score can obscure critical missing requirements or be unstable across scorers. | Still the default and available for existing integrations. |

The user reserves the final choice of model and workflow; this proposal is not a
recommendation to purchase, install, train or configure a particular model.

## Proposed protocol and limits

Offer useful alternatives or brief explanations when they help the user decide,
without treating a suggested choice as theirs. Give the user a meaningful
chance to restate the intended outcome in their own words, including the option
to decline; an opportunity is not approval. Record user-stated goal and criteria
with transcript source, separately list model inferences, and retain supporting
and opposing facts and uncertainties. Ask the most consequential unresolved
question rather than mechanically exhausting a fixed question list. A caller
reports whether restatement was offered and taken; these reports are not
independently verified.

The assessment yields `ready`, `not_ready`, or `unable_to_assess`, with
reasons and uncertainties. Malformed or missing evidence and failures should
remain visible; inability to assess must not become ready. A ready judgment
does not establish a user's understanding or authorize an inferred requirement.
Quote provenance is a syntactic check, not entailment: a selected substring can
omit negation, a contradictory passage, or critical context. The operator must
review meaning and use a blocker when a material uncertainty remains. After
closure, reevaluate the same assessment against the current transcript for Seed
generation, and retain the other generation and client gates documented in the
guide. The assessment is not a persisted approval.

Deterministic replay verifies the implementation for specific inputs, not
human intent or the stability of a model. A live study would need frozen
transcripts, rubric, prompts, model/provider/version, decoding parameters,
timestamps and raw outputs; repeated and reordered trials; independent human
labels and adjudication; and per-case disagreements, abstentions and
false-ready classifications. Even temperature zero and pinned versions do not
guarantee identical hosted outputs. Agreement between models can share a bias;
agreement with a single reviewer is not a universal truth. There is no
demonstrated universal, objective ambiguity score across domains and people.
See [verification results](evidence-readiness-verification.md) for the actual
offline test scope, commands and known failure rather than treating this
research proposal as measured performance.


## Continuation: versioned provisional scope (2026-11-12)

The earlier protocol above is historical partial work. The continuation reads
both the isolated prototype's `readiness.py` and `test_readiness_experiment.py`
from the source path in the provenance record; it retains their central idea of
fingerprinting evidence, explicit unknowns and no universal numeric authority.
It improves on both prototypes with persisted exact V1 presentation and an
explicit version-bound user response. See `bigbang/provisional_result.py` and
`mcp/tools/provisional_result.py`, the guide and new MCP tests. The guide
supersedes the earlier statement that the assessment is never persisted.

Primary sources re-opened in this execution: [G-Eval](https://aclanthology.org/2023.emnlp-main.153/),
[Prometheus](https://arxiv.org/abs/2310.08491), and
[MT-Bench/Chatbot Arena](https://arxiv.org/abs/2306.05685).
G-Eval evaluates summarization/dialogue with an existing model and a form-based
workflow; Prometheus trains a 13B evaluator on rubric-conditioned feedback and
uses reference material. Neither validates this product's readiness decisions.
The MT-Bench study identifies position, verbosity and self-enhancement biases.
Our inference is that a workflow with inspectable evidence and abstention is a
feasible reversible experiment; specialist training is an optional comparison
requiring representative labels, calibration and resources. A specialist can
share biased labels and still needs provenance, revision binding and explicit
user review. This is a design comparison, not a measured model ranking. No live
model trial, new training, specialist installation or human-validation study was
performed. The user's final model/workflow choice remains open.

Scope confirmation cannot prove feasibility or reveal omitted requirements. The
model must explain a feasibility basis and why the proposed scope is minimal;
server checks enforce presence/provenance and revision binding, not semantic
truth. Actual user feedback on our proposed V1 is tracked separately in
`provisional-v1-review.md`; synthetic approvals are only automated test data.

## Continuation review (2026-11-12)

Checkpoint `555a2aff` retains the earlier research and changes. New MCP sessions
now persist evidence policy before their first question, with an explicit legacy
creation option for compatibility. Missing policy in old serialized sessions
means legacy. New answer paths apply the existing intent/security checks and
source declarations, including corrections; assumptions cannot approve scope.

The plugin bridge returns child text to its parent without a server Seed
postprocessor (`mcp/tools/subagent.py:dispatch_plugin_terminal`). A prompt alone
cannot guarantee retention. Reviewed plugin Seeds are therefore built in the
existing domain on the server (`bigbang/reviewed_seed.py`), with approved picture,
criteria and exact version/hash/response scope record. Unmeasured scores stay
null. Old proposals that do not contain their criteria require a revised review
rather than adding transcript-valid conditions after approval. Optional model
or workflow preferences remain the user's choice; this is no live usability or
feasibility validation, and the cited research does not establish that proof.
