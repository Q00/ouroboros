# Event Payload Schema Reference

This document defines the stable payload fields for Ouroboros EventStore
events. Consumers that read events -- TUI, `ooo status`, `ooo resume-session`,
`ouroboros_query_events` -- can rely on these
fields not being removed or renamed within a given `event_version`.

## Versioning

All events persisted by Ouroboros include an `event_version` integer inside
their JSON payload.

| Version | Meaning |
|---------|---------|
| `0` | Legacy event written before schema stabilization (field absent) |
| `1` | Baseline stable schema (this document) |

**Stability guarantee:** fields documented under a given version will not be
removed or renamed within that version. New fields may be added at any time.

When `event_version` is bumped, consumers should check the version before
parsing and fail explicitly on unsupported versions rather than silently
misinterpreting changed fields.

## How event_version is stored

`event_version` lives inside the `payload` JSON column — not as a separate
database column. This avoids schema migrations and keeps the change additive.

```
events table row:
  id            = "abc-123"
  event_type    = "orchestrator.session.started"
  payload       = {"execution_id": "exec-1", ..., "event_version": 1}
  timestamp     = 2026-04-15T00:00:00Z
```

`BaseEvent.from_db_row()` extracts `event_version` from the payload and
exposes it as a first-class attribute. It does not appear in `event.data`.

## Event Type Schemas (Version 1)

### orchestrator.session.started

Emitted when a new orchestrator session begins execution.

| Field | Type | Description |
|-------|------|-------------|
| `execution_id` | `string` | Unique execution identifier |
| `seed_id` | `string` | Seed specification being executed |
| `start_time` | `string` | ISO 8601 timestamp of session start |
| `project_id` | `string` | Optional Project Map V1 join key (`project_` + full UUIDv5 hex); present on runner-owned new sessions |
| `project_root` | `string` | Optional canonical identity root used to derive `project_id`; normally the source checkout, or a validated common Git directory for positively proven linked peers with no primary owner |
| `workspace_path` | `string` | Optional canonical POSIX workspace scope relative to the active checkout root |

The three project fields are one additive identity anchor and must be consumed
together. Historical events may omit all three. They grant no execution or
acceptance authority; see [Project Map V1](./rfc/project-map-v1.md).

### orchestrator.session.completed

Emitted when a session finishes successfully.

| Field | Type | Description |
|-------|------|-------------|
| `summary` | `string` | Human-readable completion summary |

### orchestrator.session.cancelled

Emitted when a session is cancelled by the user or by auto-cleanup.

| Field | Type | Description |
|-------|------|-------------|
| `reason` | `string` | Why the session was cancelled |
| `cancelled_by` | `string` | `"user"`, `"auto_cleanup"`, or agent identifier |

### orchestrator.session.failed

Emitted when a session terminates due to an error.

| Field | Type | Description |
|-------|------|-------------|
| `error` | `string` | Error description |

### execution.ac.completed

Legacy execution event emitted when a worker execution unit associated with a
source acceptance criterion finishes. Despite the `ac` name and the historical
`passed`/`failed` status values, this event records **worker task completion**,
not a formal acceptance-criterion verdict. Formal AC verdicts are produced by
the evaluation pipeline (`ACResult` / `EvaluationSummary.ac_results`).

The event name and payload remain documented for compatibility with existing
EventStore consumers. New code that needs task-native execution events should
prefer an additive task/node event family instead of overloading this legacy
name further.

| Field | Type | Description |
|-------|------|-------------|
| `ac_id` | `string` | Legacy source acceptance-criterion identifier for the execution unit |
| `status` | `string` | Legacy worker completion status: `"passed"` means completed, `"failed"` means failed |

### execution.ac.capsule.compiled

Authority-bearing event written before an AC provider attempt. It stores only
the versioned redacted capsule manifest and its fingerprint; raw prompts,
credentials, transcripts, and absolute workspace paths are never persisted.

### execution.ac.attempt.dispatched

Authority-bearing provider-entry boundary written immediately before a runtime
is invoked. It carries a unique `ac_dispatch_id`, the capsule fingerprint, and
the minimal reconnect handle. A missing prerequisite capsule or a mismatched
fingerprint is not recoverable.

### execution.ac.dispatch.sealed

Fail-closed marker for a provider boundary whose effects may have occurred but
whose terminal result is not yet durable. Recovery must not redispatch a sealed
attempt; a later terminal lifecycle event supersedes the seal.

### execution.completion_pass.updated

Written by the completion pass (`orchestrator/completion_pass.py`) after
`execution.terminal`, while the run job is still open, each time a stage
starts. A session stage retried after a provider error is announced again with
`attempt` 2, so a stage name can appear twice; `done` is written once, last. A
pass that is skipped (see [architecture](./architecture.md#phase-2-execution))
writes none. A waiter uses it to keep the process alive until stage `done`. The aggregate is
the execution.

| Field | Type | Description |
|-------|------|-------------|
| `stage` | `string` | `review`, `play_plan`, `play`, `play_review`, `fix`, `recheck`, `play_2`, `play_review_2`, `repair`, `play_3`, then `pick_<round>` and `pick_<round>_swapped` for each earlier version compared with the best one so far, then `done` |
| `bound_seconds` | `number` | The most the stage can take (`0` for `done`) |
| `attempt` | `integer` | Which try of the stage (a session that ended in a provider error is tried once more); absent on `done` |
| `defects` | `integer` | On `fix` and `repair` only: how many defects the worker was given |
| `status` | `string` | On `done` only: `clean`, `fixed`, `fix_failed` or `review_failed` |

### auto.expectations.researched

When the Auto pipeline collects the research result after the interview,
`auto/expectations.py` emits the outcome once. Reading the same result again
produces no additional event. A blocked interview skips collection. If the
interview backend dispatches through a host plugin, Auto creates no
researcher. Neither path emits this event.

With a researcher configured, a zero timeout records `disabled`. Otherwise,
a workspace with existing code records `skipped_brownfield`. In both cases
the pipeline makes no research call.

| Field | Type | Description |
|-------|------|-------------|
| `auto_session_id` | `string` | The auto session |
| `outcome` | `string` | `ok`, `timeout`, `failed`, `skipped_brownfield` or `disabled` |
| `line_count` | `integer` | Lines the Seed carries as `SourcedScope.expected_experience` |
| `elapsed_seconds` | `number` | Time the research took |
| `timeout_seconds` | `number` | The smaller of the research timeout and the interview budget, or `0` for `disabled` and `skipped_brownfield` |

### mcp.job.acceptance_pending_observed

Emitted when a detached start exceeds its acceptance deadline while its worker
has not yet registered the actual job. The server records this observation before
returning a pending receipt. It belongs to aggregate `job_receipt`, keyed by the
job ID, **not** the `job` aggregate. It is not job acceptance, current liveness,
execution ownership, or permission to retry.

| Field | Type | Description |
|-------|------|-------------|
| `worker_pid` | positive `integer` | Worker PID observed at the startup deadline; historical only |
| `startup_timeout_seconds` | positive finite `number` | Deadline used for the detached start |

No prompts, tool arguments, request contents, or credentials are stored. A new
manager using the same EventStore can read this observation before normal job
registration. Real job events always take precedence. The observation remains
append-only historical evidence under the existing EventStore retention policy;
it does not keep a job active or create an independent cleanup owner. If the
observation write cannot complete within its two-second persistence budget or
otherwise fails, the pending response explicitly reports
`pending_receipt_persisted=false` and retains only the initiating manager's memory
fallback. Unknown event versions or malformed observation payloads are errors,
not invented pending jobs.

### mcp.job.created

Emitted when a background MCP job is created. Its owner fields let a later
process determine whether recovery is authorized.

| Field | Type | Description |
|-------|------|-------------|
| `owner_pid` | `integer` | Owning process ID; must agree with `owner_identity.pid` when the versioned identity is present |
| `owner_start_time` | `number?` | Legacy epoch process start time used for liveness on non-Linux platforms |
| `owner_identity` | `object?` | Versioned Linux owner identity; absent from historical events, non-Linux events, or when the Linux kernel identity cannot be read |
| `owner_identity.version` | `integer` | Identity schema version; currently `1` |
| `owner_identity.platform` | `string` | Always `"linux"` for version `1` |
| `owner_identity.pid` | `integer` | Positive process ID matching `owner_pid` |
| `owner_identity.boot_id` | `string` | Canonical UUID-shaped Linux kernel boot ID |
| `owner_identity.start_ticks` | `integer` | Non-negative raw `/proc/<pid>/stat` process start ticks |

`owner_identity` is additive within event version 1. Linux recovery readers
must treat a missing, malformed, or unsupported identity as unknown and must
not fall back to the legacy epoch field to prove owner death. Non-Linux readers
retain the legacy `owner_pid` plus `owner_start_time` behavior.

### mcp.job.cancelled

Emitted when a background MCP job is cancelled.

| Field | Type | Description |
|-------|------|-------------|
| `status` | `string` | Always `"cancelled"` |
| `message` | `string` | Human-readable cancellation message |

### artifact.referenced

Bounded Disposable Memory projection emitted only after the body is durable.
The aggregate is `contract/<contract_id>`. Raw child output and transcripts are
forbidden from this event; consumers must call the explicit artifact
fetch/replay API.

The event id is a UUIDv5 over the contract id alone, and exactly-once appending
matches on that id. A row written before the derivation dropped the content
address carries a different id and names a body in the filesystem store, so it
does not stand in for a publication into the database — a contract re-run after
the cutover appends its own row rather than being masked by the older one.

| Field | Type | Description |
|-------|------|-------------|
| `schema_version` | `int` | Disposable envelope schema, currently `2`. Version `1` additionally required `artifact_ref`; rows written under it keep that field and keep saying `1`, so a reader distinguishes the two shapes by this value |
| `contract_id` | `string` | Contract owning this result |
| `result.status` | `string` | `completed` or `failed` |
| `runtime_id` | `string` | Runtime that produced the artifact |
| `duration_ms` | `int` | Non-negative child duration |
| `events_emitted_count` | `int` | Runtime-authored event count; never inline events |

### orchestrator.progress.updated

Emitted periodically during execution with runtime progress.

| Field | Type | Description |
|-------|------|-------------|
| `progress` | `object` | Nested progress state (structure varies by runtime) |
| `progress.runtime_status` | `string?` | Runtime-reported status when available |

### Interview latency events

The following interview events carry the same privacy-safe `timings_ms`
object for newly measured handler turns:

- `interview.response.emitted`: a question-bearing start, answer, or resume response.
- `interview.completed`: a turn that completes without returning another question.
- `interview.failed`: a terminal failure, including completion and question generation.
- `interview.question_generation.parent_handoff`: question generation delegated to the
  parent session after a provider envelope violation.

Historical rows written before phase timing was introduced may not contain
`timings_ms`. A `null` phase means no separate duration was recorded for that
phase; it does not mean zero milliseconds or prove that related work did not
execute inside another measured phase.

| `timings_ms` field | Type | Description |
|--------------------|------|-------------|
| `total` | `number?` | Monotonic server-side handler time through terminal event creation |
| `ambiguity_scoring` | `number?` | Time spent in a separately measured live ambiguity-scoring call |
| `question_generation` | `number?` | Time spent awaiting question generation or atomic turn planning |
| `advisory_build` | `number?` | Time spent preparing server-side advisory request metadata |

`total` is not user-observed wall time. It excludes work performed by the host
after the MCP response returns. In particular, `advisory_build` does not
measure execution of host-side advisory fan-out. `question_generation` may
include adapter/client startup and provider latency because those operations
remain inside the question-generation boundary.

Once enough answers are available, the normal interview path uses an atomic
turn planner to produce the next question and ambiguity assessment together.
Its elapsed time is recorded under `question_generation`; `ambiguity_scoring`
is `null` for that combined operation. The two costs cannot be recovered from
this timing object, and a non-null planning duration alone does not prove that
the ambiguity assessment succeeded.

Event-specific fields remain additive. The benchmark exporter allowlists only
the non-content metadata needed for phase analysis:

| Event | Additional fields |
|-------|-------------------|
| `interview.response.emitted` | `response_kind`, `round_number`, `payload_chars`, `transcript_chars`, `ambiguity_prefix_present`, `is_length_guard` |
| `interview.completed` | `total_rounds` |
| `interview.failed` | `phase`, existing bounded `error` diagnostics |
| `interview.question_generation.parent_handoff` | `phase`, `reason_code`, optional `provider_error_type` |

Use `scripts/export_interview_latency.py` when sharing benchmark evidence. The
exporter excludes failure text and all non-allowlisted payload fields.

### Interview closure fields

These additive fields record how many questions an interview asks and why it
does or does not close, by calling surface. Every value is a number or a label
from a closed set; none carries question, answer or justification text. They are
labels only and grant nothing: no code reads them to authorize, route or relax
an interview. They stay in the local EventStore. `ouroboros.telemetry` sends no
interview event, and `scripts/export_interview_latency.py` does not export these
fields. Rows written before these fields existed omit them; readers must treat a
missing field as unknown. `ouroboros init list --summary` reads them.

| Event | Field | Type | Description |
|-------|-------|------|-------------|
| `interview.started` | `surface` | `string?` | `console`, `mcp`, `cli_init`, `auto`, or `unknown` |
| `interview.started` | `host` | `string?` | For a start inside an MCP request: the host family the server normalized from `clientInfo.name` (`claude_code`, `codex`, `opencode`, `other_known`, `unknown`); absent otherwise |
| `interview.response.recorded` | `answer_source` | `string?` | `from_user`, `from_code`, `auto_confirmed`, `from_research`, `from_auto`, or `unknown` |
| `interview.response.recorded` | `batch_submission_id` | `string?` | Each submission groups newly saved batch answers under one ID. Distinct IDs count submissions with at least one recorded response. If an event write fails after the answers are saved, a group can be incomplete or missing. Retrying the same answers does not recreate missing events. |
| `interview.response.recorded` | `selected_count` | `int?` | Number of selected indices in this batch answer, zero for free text. |
| `interview.response.recorded` | `input_chars` | `int?` | Unicode code points in submitted batch answer text before preview truncation, zero for selections. This measures payload length, not keystrokes. Use `answer_source` for attribution. Missing fields mean unmeasured. |
| `interview.response.recorded` | `closure` | `object?` | CLI `init` only: the closure snapshot after scoring this answer |
| `interview.response.emitted` | `closure` | `object?` | `start` and `answer` responses: the snapshot that led to asking this question instead of closing |
| `interview.completed` | `closure` | `object?` | The snapshot that closed the interview |

`surface` comes from the caller. The console back end and `ooo auto` (CLI and
MCP) set it for the interviews they drive, and CLI `init` passes it directly.
A start made inside an MCP request with no caller label is `mcp`. `host` reuses
the server's existing normalization of `clientInfo.name`
(`ouroboros.mcp.host_context`): a name outside the ones it recognizes records
`other_known`, and a host that sends no name records `unknown`. The raw client
name is never stored.

`answer_source` comes from a declared `answer_provenance` (`requester` is
`from_user`, `repo_fact` is `from_code`, `assumption` is `from_auto`), then from
the advertised prefix: `[from-code][auto-confirmed]` is `auto_confirmed`,
`[from-code]` or `[from-repo]` is `from_code`, `[from-research]` is
`from_research`, `[from-user]` or `[from-auto][requester]` is `from_user`, and
`[from-auto]`, `[from-safe-default]`, `[from-assumption]` or `[from-inference]`
is `from_auto`. An unprefixed answer is `from_user` on the console and in CLI
`init`, where a person types it, and `unknown` elsewhere.

The `closure` snapshot:

| Field | Type | Description |
|-------|------|-------------|
| `answered_rounds` | `int` | Answered rounds when the snapshot was taken |
| `is_brownfield` | `bool` | Whether the context-clarity floor applies |
| `threshold` | `number` | The ambiguity threshold the gate used (`0.2`) |
| `ambiguity_score` | `number?` | Overall ambiguity, rounded to 4 places; `null` when the turn was not scored |
| `clarity` | `object?` | Per-dimension clarity: `goal_clarity`, `constraint_clarity`, `success_criteria_clarity`, and `context_clarity` for brownfield; `null` when unscored |
| `floors_passed` | `object?` | The same keys, `true` when that dimension meets its completion floor; `null` when unscored |
| `streak` | `int` | Consecutive qualifying turns (`completion_candidate_streak`) |
| `streak_required` | `int` | Qualifying turns the gate needs to close (`2`) |
| `verdict` | `string` | `unscored`, `above_threshold`, `floors_unmet`, `qualified` (score and floors pass; streak not met), `passed`, or `safe_default` (closed by `ooo auto`'s audited safe-default synthesis) |

CLI `init` closes on the user's confirmation, not on the streak, so its
qualifying snapshots read `qualified`.

### interview.seed_forced

Emitted after a Seed is generated with `force` set, bypassing the closure gate:
the console's "Write the spec now", `ouroboros_generate_seed(force=true)` on the
in-process path, `ooo auto`'s ledger-evidence close, or CLI "Generate Seed
anyway". Aggregate type `interview`; aggregate id the interview session id.

| Field | Type | Description |
|-------|------|-------------|
| `answered_rounds` | `int` | Answered rounds when the Seed was forced |
| `interview_completed` | `bool` | Whether the interview was already marked completed |
| `closure` | `object` | The closure snapshot of the score the Seed was stamped with |

### workflow.run.created / completed / failed / cancelled

Durable lifecycle events for #956 Workflow IR runs. All events share the
``workflow_ir`` aggregate type and use ``WorkflowSpec.spec_id`` as
``aggregate_id``. See ``docs/agentos/workflow-ir-v1.md`` for the boundary
contract; ``#1134`` adds the durable lifecycle family on top.

| Field | Type | Description |
|-------|------|-------------|
| `workflow_id` | `string` | ``WorkflowSpec.spec_id`` (mirrors ``aggregate_id``) |
| `schema_version` | `int` | Lifecycle schema version (currently `1`) |
| `timestamp` | `string` | ISO 8601 UTC timestamp |
| `reason_code` | `string?` | Required on `run.failed` and `run.cancelled` |
| `refs` | `string[]?` | Bounded ``ControlContract`` / ``IOJournal`` ids — never raw payload |

### workflow.node.scheduled / started / completed / failed / retried

Per-node lifecycle records anchored to a ``WorkflowNode.node_id``.

| Field | Type | Description |
|-------|------|-------------|
| `workflow_id` | `string` | ``WorkflowSpec.spec_id`` (mirrors ``aggregate_id``) |
| `node_id` | `string` | ``WorkflowNode.node_id`` |
| `attempt` | `int?` | Node attempt number (>= 1); absent on run-level events |
| `reason_code` | `string?` | Required on `node.failed` and `node.retried` |
| `data` | `object?` | Bounded, redacted hints — raw prompt/stdout/stderr/credentials are rejected by validation |

### workflow.edge.traversed

Records that an ``WorkflowEdge.edge_id`` was traversed during execution.

| Field | Type | Description |
|-------|------|-------------|
| `edge_id` | `string` | ``WorkflowEdge.edge_id`` |
| `attempt` | `int?` | Source node attempt at traversal time |

### workflow.checkpoint.saved

Links a checkpoint save to its ``CheckpointStore`` reference ids.

| Field | Type | Description |
|-------|------|-------------|
| `refs` | `string[]` | One or more bounded checkpoint references |

The lifecycle family is registered on the EventStore via
``append_workflow_lifecycle_event`` / ``replay_workflow_lifecycle``. No
existing event family is modified. Payloads are size-bounded
(``MAX_WORKFLOW_LIFECYCLE_DATA_BYTES``), refs are count/per-ref/serialized
size-bounded, and both reject replay-unsafe names (``stdout``, ``stderr``,
``prompt``, ``api_key``, ``token`` and similar secret/raw-output names) so
durable lifecycle history can be replayed without leaking raw payload material.

## I/O journal preview settings

Set `OUROBOROS_IO_JOURNAL_PREVIEWS` in the environment of the process that
records tool and LLM calls. Previews help explain a run while limiting how much
input and output the journal stores.

| Value | Preview recorded |
|-------|------------------|
| `on` (default when unset) | Retains a size-limited excerpt. It may contain sensitive text. |
| `off` | Omits the preview field. |
| `redacted` | Normally replaces text with a length marker such as `<redacted len=42>`. See the exception below. |

The `redacted` mode preserves text that starts with `<redacted len=` and
ends with `>`. The entire value can remain visible, even if it contains
more than a length marker. Before sharing a journal, check `args_preview`,
`result_preview`, `prompt_preview` and `completion_preview`.

An unrecognized value falls back to `off`. Hashes and call metadata remain
available in all three modes.

The environment variable supplies the default. A caller that passes an
explicit `privacy` mode to `shape_preview` overrides that default, even
when the environment variable is `off`.

To disable previews by default, set the variable before starting a new run.

```bash
export OUROBOROS_IO_JOURNAL_PREVIEWS=off
```

The setting applies to previews in newly recorded events. Review existing
records and other event fields separately before sharing them.

## Adding new event types

When introducing a new event type:

1. Add a factory function in `src/ouroboros/events/`.
2. Document the payload fields in this file under the current version.
3. Existing consumers are not affected — new types are additive.

When changing an existing event type's payload:

1. If adding a new field: add it here, no version bump needed.
2. If removing or renaming a field: bump `event_version` in `BaseEvent`,
   document the change under the new version heading, and update consumers.
