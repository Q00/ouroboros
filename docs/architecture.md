# Ouroboros Architecture

## System Overview

Ouroboros is a **specification-first AI workflow engine** that transforms vague ideas into validated specifications before execution. Built on event sourcing with a rich TUI interface, it provides complete lifecycle management from requirements to evaluation.

Agent OS terminology is intentionally locked so kernel-level PRs do not blur
runtime context, control contracts, transport, and observability. See
[Agent OS Kernel Terminology](./contributing/agent-os-kernel-terminology.md)
for the canonical meanings of `AgentRuntimeContext`, `ControlPlane`,
`ControlContract`, `Directive`, `ControlBus`, and `IOJournal`.

```
┌─────────────────────────────────────────────────────────────────────────────────────────────────────┐
│                            USERLEVEL PROGRAMS LAYER  (Section 7)                                     │
│        Installable plugins:  github-pr-ops  ·  jira-sync  ·  release-coordinator   ...               │
│        First-party programs: ooo auto       ·  ooo run    ·  ooo pm                                  │
└──────────────────────────────────────────────┬──────────────────────────────────────────────────────┘
                                               │ declared manifest contract / declared scopes
                                               ▼
┌─────────────────────────────────────────────────────────────────────────────────────────────────────┐
│                          OUROBOROS ARCHITECTURE  (core, Sections 1–6)                                │
├─────────────────────────────────────────────────────────────────────────────────────────────────────┤
│                                                                                                     │
│  ┌─────────────────────┐     ┌─────────────────────┐     ┌─────────────────────┐                 │
│  │  SKILLS & AGENTS    │     │      CORE LAYER     │     │      PRESENTATION    │                 │
│  │     REGISTRY        │     │                     │     │      LAYER           │                 │
│  │  ┌───────────────┐  │     │  ┌───────────────┐  │     │  ┌───────────────┐  │                 │
│  │  │   Skills      │──┼─────┼─▶│   Seed Spec    │──┼─────┼─▶│   TUI Dashboard │  │                 │
│  │  │   (23)        │  │     │  │   (Immutable)  │  │     │  │   (Textual)   │  │                 │
│  │  └───────────────┘  │     │  └───────────────┘  │     │  └───────────────┘  │                 │
│  │                     │     │                     │     │                     │                 │
│  │  ┌───────────────┐  │     │  ┌───────────────┐  │     │  ┌───────────────┐  │                 │
│  │  │   Agents      │──┼─────┼─▶│  Acceptance    │──┼─────┼─▶│   CLI Interface│  │                 │
│  │  │   (21)        │  │     │  │  Criteria Tree │  │     │  │   (Typer)    │  │                 │
│  │  └───────────────┘  │     │  └───────────────┘  │     │  └───────────────┘  │                 │
│  └─────────────────────┘     └─────────────────────┘     └─────────────────────┘                 │
│           │                         │                         │                                 │
│           └─────────────────────────┼─────────────────────────┘                                 │
│                                      │                                                         │
│           ┌─────────────────────────┼─────────────────────────┐                                 │
│           │                         │                         │                                 │
│  ┌─────────────────────┐     ┌─────────────────────┐     ┌─────────────────────┐                 │
│  │    EXECUTION LAYER   │     │    STATE LAYER     │     │    ORCHESTRATION    │                 │
│  │                     │     │                     │     │      LAYER         │                 │
│  │  ┌───────────────┐  │     │  ┌───────────────┐  │     │  ┌───────────────┐  │                 │
│  │  │ Execution    │  │     │  │ Event Store  │  │     │  │ 6-Phase       │  │                 │
│  │  │   Engine     │  │     │  │  (SQLite)    │  │     │  │ Pipeline      │  │                 │
│  │  └───────────────┘  │     │  └───────────────┘  │     │  └───────────────┘  │                 │
│  │                     │     │                     │     │                     │                 │
│  │  ┌───────────────┐  │     │  │ Checkpoint   │  │     │  │ PAL Router    │  │                 │
│  │  │ Model Router │  │     │  │   Store      │  │     │  │ (Cost Opt.)   │  │                 │
│  │  └───────────────┘  │     │  └───────────────┘  │     │  └───────────────┘  │                 │
│  └─────────────────────┘     └─────────────────────┘     └─────────────────────┘                 │
│                                                                                                     │
└─────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

## Core Components Overview

### 1. Skills & Agents Registry
**Auto-discovery of bundled skills and agents that ship with Ouroboros core**
- Skills: 23 core workflow skills (auto, brownfield, cancel, config, evaluate, evolve, help, idk, interview, ooo, pm, publish, qa, ralph, resume-session, run, seed, setup, status, tutorial, unstuck, update, welcome)
- Agents: 21 specialized agents for different thinking modes
- Hot-reload capabilities without restart
- Magic prefix detection (`/ouroboros:`)

> **Note**: This layer is the in-process registry of bundled skills and agents
> that ship with core. It is **not** the user-installable UserLevel plugin
> layer (introduced in [#725](https://github.com/Q00/ouroboros/issues/725)).
> User-installable plugins live one layer above this — see
> [`Section 7: UserLevel Programs Layer`](#7-userlevel-programs-layer) below.
> The full layer-model and contract are described in issue
> [#725](https://github.com/Q00/ouroboros/issues/725); a long-form RFC is
> being drafted in PR [#743](https://github.com/Q00/ouroboros/pull/743) and
> will land at `docs/rfc/userlevel-plugins.md` once merged. Do not conflate
> the two registries in PRs.

### 2. Core Layer
**Immutable data models and specifications**
- Seed: Immutable frozen Pydantic model
- Acceptance Criteria Tree: Recursive decomposition with MECE principle
- Ontology schema: Structural validation
- Version tracking and ambiguity scoring

### 3. Execution Layer
**Evolutionary execution with feedback loops**
- Self-referential persistence loop with verification
- Dependency-aware parallel execution
- Automatic scaling and resilience

### 4. State Layer
**Event sourcing for complete auditability**
- SQLite event store with append-only writes
- Full replay capability
- Checkpoint system with compression
- Disposable Memory artifact bodies in `.ouroboros/artifacts/artifacts.db`,
  one row per contract; the EventStore keeps only the bounded envelope, which
  names the contract and never the body
- 5 optimized indexes for performance

### 5. Orchestration Layer

CLI workflow runs, MCP seed execution, and evolution generations assemble
`OrchestratorRunner` through `orchestrator/runner_factory.py`. The builder
initializes the checkpoint store and applies common depth and worker defaults;
each entry point supplies its resolved request, workspace, and host context.
**5-phase pipeline ensuring comprehensive execution**
- Phase 0: Big Bang (Interview → Seed)
- Phase 1: PAL Router (Cost optimization)
- Phase 2: Execution (dependency-staged AC fan-out to agent runtimes)
- Phase 3: Resilience (Lateral thinking)
- Phase 4: Evaluation (3-stage pipeline)

### 6. Presentation Layer
**Rich TUI interface with real-time visibility**
- Textual-based dashboard with live updates
- AC tree visualization with progress tracking
- Agent activity monitor
- Cost tracking and drift visualization
- Interactive debugging capabilities

### 7. UserLevel Programs Layer

**Workflows composed on top of core primitives via a declared manifest
contract** — both first-party programs that ship today (`ooo auto`, `ooo run`,
`ooo pm`) and a planned third-party plugin surface (introduced in
[#725](https://github.com/Q00/ouroboros/issues/725); long-form RFC in flight
in PR [#743](https://github.com/Q00/ouroboros/pull/743), which will land at
`docs/rfc/userlevel-plugins.md`). The third-party install surface
(`ooo plugin add ...`) is not yet implemented on `main`; this section
documents the architectural target so PRs can be discussed in consistent
terms.

This layer is distinct from the in-process Skills & Agents Registry
(Section 1):

- **Skills & Agents Registry** = in-process subsystem of bundled
  skills/agents that ship with core. Discovered via `/ouroboros:` magic
  prefix. Used by `ooo interview`, `ooo qa`, etc.
- **UserLevel Programs Layer** = workflows composed on top of core
  primitives via a declared manifest contract. First-party programs
  shipped today: `ooo auto`, `ooo run`, `ooo pm`. Installable third-party
  plugins (e.g. `github-pr-ops`, `merge-assistant`, `jira-sync`) are
  **planned**: the manifest schema is being prototyped at
  [Q00/ouroboros-plugins/schemas/0.1/](https://github.com/Q00/ouroboros-plugins/tree/main/schemas/0.1)
  and the `ooo plugin add <repo-url>` install surface is tracked under
  [#725](https://github.com/Q00/ouroboros/issues/725); it does not exist
  on `main` yet. First-party and installable programs will share the
  same manifest format.

```text
+----------------------------------------------------------------------+
| UserLevel Programs Layer                                             |
|                                                                      |
|   Shipped (first-party):     ooo auto   ooo run   ooo pm             |
|   Planned (third-party):     github-pr-ops  jira-sync  ...  (#725)   |
+--------------------------+-------------------------------------------+
                           | declared manifest contract
                           v
                      Ouroboros core
                      (Sections 1–6 above)
```

**Why a separate layer?** To keep `ooo auto` coherent (`goal → interview
→ Seed → handoff` only), keep core small, and route domain-specific
operational workflows (GitHub PR ops, Jira triage, Slack incident
response) into pluggable packages rather than into core or `ooo auto`.

**Manifest contract**: see [Q00/ouroboros-plugins/schemas/0.1/](https://github.com/Q00/ouroboros-plugins/tree/main/schemas/0.1). Core currently supports archived v0.1 plus a local v0.2 extension for optional hook declarations.

> **Terminology guard**: in this codebase, "plugin" by itself can refer to
> either the in-process Skills/Agents Registry or the UserLevel Programs
> Layer. When writing PRs or docs, qualify the term — e.g.
> "skill plugin" (Section 1) vs "UserLevel plugin" (Section 7). When in
> doubt, link the relevant section.

## Philosophy

### The Problem

Human requirements arrive **ambiguous**, **incomplete**, **contradictory**, and **surface-level**. If AI executes such input directly, the result is GIGO (Garbage In, Garbage Out).

### The Solution

Ouroboros applies two ancient methods to transmute irrational input into executable truth:

1. **Socratic Questioning** - Reveals hidden assumptions, exposes contradictions, challenges the obvious
2. **Ontological Analysis** - Finds the root problem, separates essential from accidental, maps the structure of being

## The Six Phases

```
Phase 0: BIG BANG         -> Crystallize requirements into a Seed
Phase 1: PAL ROUTER       -> Select appropriate model tier
Phase 2: EXECUTION        -> Fan out and execute acceptance criteria
Phase 3: RESILIENCE       -> Handle stagnation with lateral thinking
Phase 4: EVALUATION       -> Verify outputs at three stages
Phase 5: SECONDARY LOOP   -> Process deferred TODOs
         ↺ (cycle back as needed)
```

### Phase 0: Big Bang

The Big Bang phase transforms vague ideas into crystallized specifications through iterative questioning. **The seed is auto-generated at the end of this phase** — users do not need to author seeds manually in the normal flow.

**Components:**
- `bigbang/interview.py` — InterviewEngine for conducting Socratic interviews
- `bigbang/ambiguity.py` — Ambiguity score calculation
- `bigbang/seed_generator.py` — Seed generation from interview results

**Process:**
1. User provides initial context/idea (`ooo interview "..."` in Claude Code, or via MCP tools)
2. Engine asks clarifying questions (up to MAX_INTERVIEW_ROUNDS)
3. Ambiguity score calculated after each response
4. Interview completes when ambiguity <= 0.2
5. Immutable Seed auto-generated and stored in `~/.ouroboros/seeds/`

**Gate:** Ambiguity <= 0.2

### Phase 1: PAL Router (Progressive Adaptive LLM)

The PAL Router picks a model tier for each unit of work and escalates it on retry.
It is a stateless decision point in the orchestrator; there is no `routing/` package
(`src/ouroboros/router/` is the unrelated skill-dispatch router).

**Components:**
- `orchestrator/model_routing.py` - Tier ladder, `build_model_router()`, and per-unit `decide_model()`
- `orchestrator/effort_routing.py` - Sibling policy for reasoning effort (not model tier)
- `config/models.py` - `EconomicsConfig` and `TierConfig` (tier definitions and thresholds)

**Tiers:**
| Tier | `cost_factor` (shipped default) |
|------|------|
| FRUGAL | 1 |
| STANDARD | 10 |
| FRONTIER | 30 |

**Starting tier:**
- The base tier is one tier above `economics.default_tier`, capped at frontier: the shipped `frugal` gives `standard`, and both `standard` and `frontier` give `frontier`.
- Top-level ACs and decomposed children without an explicit trust signal start at the base tier.
- In adaptive efficiency mode, a decomposed child whose decomposition carries an explicit trust signal starts one tier lower, never below frugal. That equals `default_tier` when it is `frugal` or `standard`, but is `standard` when it is `frontier`. Quality-first runs never lower.
- An execution-profile hint can suggest a different starting tier.
- No complexity score is computed: token count, tool count, and AC depth do not affect the tier.
- The shipped ladder is each runtime's own default: `haiku`/`sonnet`/`opus` on Claude Code, `flash`/`pro` on Gemini CLI, and `default` (no `--model`) on Codex. Ids an earlier release shipped resolve to the same defaults.
- Routing stays dormant, leaving model choice to the runtime, when `OUROBOROS_MODEL_TIER_ROUTING` is `0`, `off`, or `false`; when an explicit Execute-stage model pin is in effect; when the runtime backend has no mapped tier ladder (for example OpenCode); when Codex runs on plain automatic model selection (opt in with `OUROBOROS_MODEL_TIER_ROUTING=1`); or when no tier names a model, as with the shipped Codex ladder.

**Escalation:** failures move a unit toward the frontier tier. Top-level ACs on the bounded route path escalate in `orchestrator/route_escalation.py` (`advance_route()`); the retry-count rule in `decide_model()` (`orchestrator/model_routing.py`) covers the remaining units.

**No downgrade path:** a tier is never lowered after consecutive successes.
`economics.downgrade_success_streak` is accepted by the config schema, but nothing reads it.

### Phase 2: Execution

The execution phase fans seed acceptance criteria out to agent runtimes,
optionally splitting an AC into sub-ACs when it genuinely spans multiple
independently-verifiable units.

> **Note:** an earlier methodology-first executor (`execution/double_diamond.py`
> + `execution/decomposition.py` + `execution/atomicity.py`) was removed once it
> was found to have no live caller. Its philosophy (understand-then-judge,
> disciplined recursion) survives as the live executor's discipline; the modules
> below are the live path.

**Components:**
- `orchestrator/parallel_executor.py` - Live recursive AC executor (dependency-staged fan-out, profile-based decomposition, evidence-gated delivery)
- `orchestrator/decomposition_params.py` - Profile-driven decomposition prompts (axis / `min_unit` / branching)
- `orchestrator/runner.py` - Orchestration entry point and dependency analysis
- `orchestrator/process_local_authority.py` - Runner-owned process-local authority lifecycle, including liveness leases and retry retention

**Dependency planning:**

For dependency-analyzed AC execution, the analyzer combines structured constraints
with inferred edges and computes deterministic topological levels. A cycle in the
resulting graph returns `Result.err(DependencyCycleError)`, including the blocked
AC indices (which may also contain downstream dependents). The runner must not
replace this error with an independent parallel plan: it records the planning
failure through its existing session failure path before dispatching any workers.
Direct planner callers receive the same `ExecutionPlanningError`-compatible error.

Cycle detection does not add model calls or attempt automatic graph repair.
Ordinary provider or response-parsing failures still use the existing structured
fallback, which is checked for cycles too. Explicit sequential execution and
reuse of a persisted resume plan retain their existing behavior.

**Recursive Decomposition:**

Each AC defaults to **atomic** execution. Preflight splitting is retired: a split
may be proposed only after an evidence-backed `TOO_BIG` bounce. It is accepted as
`MIN_SUB_ACS`–`MAX_SUB_ACS` (2–5) sub-ACs only when it genuinely spans multiple
units along the profile's axis — splitting is conservative because each sub-AC
costs a full agent session. Sub-ACs recurse within a bounded depth.

Key constraints:
- `DEFAULT_MAX_DECOMPOSITION_DEPTH = 2`; any non-negative depth remains accepted through Seed/env/CLI for backward compatibility. Depths `0..4` may use Routing D crash replay: the maximum five-way tree has 780 child nodes and the completion/pause envelope is derived from that durable boundary. Larger values execute through the historical legacy parallel path without the Routing D resume-owner guarantee. At the configured cap a non-atomic unit executes as atomic with a recorded depth warning.
- Failures are handled by an attempt-then-bounce loop (bounded retries + evaluation feedback) rather than ever-deeper pre-execution splitting
- Children are dependency-sorted and executed within each level

Delivery receipts are matched against completed runtime tool calls. Shell transport
wrappers are normalized conservatively, including POSIX `sh -c` and native Windows
PowerShell `-Command` wrappers, while trailing or executable PowerShell arguments are
rejected. Command and test claims must still match successful journal entries exactly.

Values above `4` remain executable on the legacy path, but cannot authorize
Routing D route switching or its crash-resumable parallel owner. Reducing the
value to `4` or less opts a fresh run into that stronger durable boundary.

Malformed wrapper receipts remain rejected. A current-attempt Bash start/completion pair for the exact trusted wrapper and inner command changes the rejection to `EVIDENCE_FORM_MISMATCH` with guidance to retry using a contract-compliant receipt; a failed command also counts as related work, and classification grants no artifact authority. Missing or untrusted runtime support retains `FABRICATION_SUSPECTED`. The trusted runner opens all three output parent chains before the inner command starts, then publishes exclusively through held no-follow directory capabilities with inode and parent postvalidation. Its isolated bootstrap freezes the directory helper together with the runner; the task cannot supply that helper. The inner command keeps its existing execution contract.

For the current recursive execution flow, see [parallel_executor.py](../src/ouroboros/orchestrator/parallel_executor.py) and [runner.py](../src/ouroboros/orchestrator/runner.py).

**Completion pass (between execution and evaluation):**

A request names a kind of product ("a racing game", "a to-do app") but not
everything a user of that kind of product expects. For new work (a workspace
with no existing code), `ooo auto` researches that list once, beside the
interview: `auto/expectations.py` runs one read-only agent session, with live
web search where the backend offers it, and the Seed carries the result as
`SourcedScope.expected_experience`. The list covers capabilities and what the
product looks and feels like in use. When typical products of the requested
scope share a quantity, size, speed, or visual treatment, the research includes
it so the worker and the review can check it.

One worker attempt can still miss lines of that list, or break the request's
basic use while it adds them, and the formal evaluation judges only the Seed's
criteria. So after a run of such a Seed completes, and before evaluation,
`orchestrator/completion_pass.py` reviews and completes the product:

1. A read-only reviewer reads the code and lists defects: first anything in
   the request's basic use that does not work for a first-time user, then each
   expected line the code does not do yet.
2. When the app runs in a web browser from a static page and a Chromium-family
   browser is installed (not on Windows), it is played. A read-only reviewer
   writes a short first-time-user play script, `orchestrator/playtest.py` runs
   it in that browser headless over `--remote-debugging-pipe`, serving the app
   read-only on a loopback port, and a reviewer looks at the screenshots and
   lists what that user sees broken. The reviewer flags text too small or faint
   to read at a glance and required controls that appear only on hover, so the
   worker sees both in the repair list. The play also notes what the reviewer
   should not take for the app's fault: typing that reached no text field, and
   a step during which the page drew far fewer frames than at its best (it
   counts them from an isolated world the page cannot see). It counts the
   frames the browser draws on its empty page before the app loads too: when
   that page drew at a user's rate and the app drew fewer than 10 frames a
   second, the note says the slowness is the app's own drawing, which a user
   would see as well, instead of a browser slower than a user's. It also notes
   what the loaded page's layout says: rules a stylesheet's browser dropped
   (a bracket left open swallows every rule after it) and controls outside a
   window the page cannot scroll. Screenshots and the script are kept under
   `.ouroboros/playtest/` in the app's directory.
3. A worker with the run's tools and permission mode fixes both lists, basic
   use first. It gets the screenshots and, when it has a shell, a command that
   has the script played again; the command only leaves a request under
   `.ouroboros/playtest/check/`, and the pass, on the host, plays and answers,
   so a sandboxed worker can use it.
4. A second read-only code review lists what now stops the app from loading or
   working, and the app is played and looked at once more.
5. A worker repairs what step 4 found, once, and the app is played again.
6. The played versions are compared to keep the best
   (`orchestrator/app_versions.py` keeps their regular files in memory,
   outside `.ouroboros/`, `.git` and `node_modules`). Starting from the
   version played last, each earlier played version, the one just before it
   first, is compared with the best so far: a read-only reviewer says which of
   two plays' screenshots a first-time user would rather get, then again with
   the two named the other way round, and when both prefer the earlier
   version it becomes the best so far. The best is written back at the end;
   files made after it stay, and a write that fails part-way is undone.

**Limits and skip conditions**

The research timeout is the smaller of the interview budget and
`OUROBOROS_AUTO_EXPECTATIONS_TIMEOUT` (default 180 s). Set the variable to
`0` to disable research. An interview backend that delegates to a host plugin
also skips research. See [research outcomes](./events.md#autoexpectationsresearched)
for the events to expect.

The completion pass requires a completed run, a Seed with expected experience
and a runtime that can run the sessions without host plugin dispatch. A
delegating parent limits both sessions to its tools. If the worker has no
writing tool, the pass is skipped.

Each play has a 180 s limit, after which the host stops the browser. Each
session has a hang guard and one retry after a provider error. The pass
leaves the run verdict unchanged, even if the review fails. When it runs,
it adds a `completion_pass` record to the run result and announces each
stage, including retries and the final `done`, with an
[`execution.completion_pass.updated` event](./events.md#executioncompletion_passupdated).
The module docstrings are the contract.

### Phase 3: Resilience

When execution stalls, the resilience system detects stagnation and applies lateral thinking.

**Components:**
- `resilience/stagnation.py` - Stagnation detection (4 patterns)
- `resilience/lateral.py` - Persona rotation and lateral thinking

**Stagnation Patterns (4):**

| Pattern | Detection | Default Threshold |
|---------|-----------|-------------------|
| **SPINNING** | Same output hash repeated (SHA-256) | 3 repetitions |
| **OSCILLATION** | A→B→A→B alternating pattern | 2 cycles |
| **NO_DRIFT** | Drift score unchanging (epsilon < 0.01) | 3 iterations |
| **DIMINISHING_RETURNS** | Progress improvement rate < 0.01 | 3 iterations |

Detection is stateless — all state passed via `ExecutionHistory` (phase outputs, error signatures, drift scores).

**Personas (5):**

| Persona | Strategy | Best For (Affinity) |
|---------|----------|---------------------|
| **HACKER** | Unconventional workarounds | SPINNING |
| **RESEARCHER** | Seek more information | NO_DRIFT, DIMINISHING_RETURNS |
| **SIMPLIFIER** | Reduce complexity | DIMINISHING_RETURNS, OSCILLATION |
| **ARCHITECT** | Restructure fundamentally | OSCILLATION, NO_DRIFT |
| **CONTRARIAN** | Challenge all assumptions | All patterns |

Each persona generates a thinking prompt (not a solution). `suggest_persona_for_pattern()` recommends the best persona for a given stagnation type based on these affinities.

### Phase 4: Evaluation

Three-stage progressive evaluation ensures quality while minimizing cost.

**Components:**
- `evaluation/pipeline.py` - Evaluation pipeline orchestration
- `evaluation/mechanical.py` - Stage 1: Mechanical checks
- `evaluation/semantic.py` - Stage 2: Semantic verification
- `evaluation/consensus.py` - Stage 3: Multi-model consensus
- `evaluation/trigger.py` - Consensus trigger matrix

**Stages:**
1. **Mechanical ($0)** — Lint, build, test, static analysis, coverage (threshold: 70%)
   - Auto-detects project language from marker files (e.g., `uv.lock` → Python/uv, `Cargo.toml` → Rust, `go.mod` → Go, `package-lock.json` → Node). Supported: Python, Rust, Go, Zig, Node (npm/pnpm/bun/yarn).
   - Projects can override or extend commands via `.ouroboros/mechanical.toml`. Overrides are validated against an executable allowlist for security in CI/CD environments.
   - If no command is configured, Stage 1 checks are skipped and evaluation proceeds to Stage 2, but a skipped check is not evidence: the result is unverified, never approved.
   - If any check fails → pipeline stops, returns failure
   - Stage 1 is the only stage that can grant acceptance: approval requires at least one executed check and every check passing.
2. **Semantic ($$)** — AC compliance, goal alignment, drift, uncertainty scoring
   - Advisory: non-compliance, a score below 0.8, or reward-hacking risk >= 0.7 withholds approval; a favorable review grants nothing on its own and is attached as feedback
   - Uses Standard tier model (temperature: 0.2)
3. **Consensus ($$$)**: Multi-model voting, only when triggered by 1 of 6 conditions; advisory like Stage 2 (a rejection withholds, an approval cannot lift a Stage 2 block or grant acceptance)
   - Simple mode: 3 models vote (GPT-4o, Claude Sonnet 4, Gemini 2.5 Pro), 2/3 majority required
   - Deliberative mode: Advocate/Devil's Advocate/Judge roles with ontological questioning

**6 Consensus Trigger Conditions** (checked in priority order):
1. Seed modification (seeds are immutable — any change requires consensus)
2. Ontology evolution (schema changes affect output structure)
3. Goal reinterpretation
4. Seed drift > 0.3
5. Stage 2 uncertainty > 0.3
6. Lateral thinking adoption

For the current evaluation flow, see [pipeline.py](../src/ouroboros/evaluation/pipeline.py) and [definitions.py](../src/ouroboros/mcp/tools/definitions.py).

For failure modes, error-handling guidance, and configuration reference, see the [Evaluation Pipeline Guide](./guides/evaluation-pipeline.md).

## Module Structure

```
src/ouroboros/
|
+-- core/           # Foundation: types, errors, seed, context
|   +-- types.py       # Result type, type aliases
|   +-- errors.py      # Error hierarchy
|   +-- seed.py        # Immutable Seed specification
|   +-- context.py     # Workflow context management
|   +-- ac_tree.py     # Acceptance criteria tree
|
+-- bigbang/        # Phase 0: Interview and seed generation
+-- resilience/     # Phase 3: Stagnation and lateral thinking
+-- evaluation/     # Phase 4: Three-stage evaluation
|
+-- orchestrator/   # Runtime abstraction and orchestration
|   +-- adapter.py     # AgentRuntime protocol, ClaudeAgentAdapter
|   +-- codex_cli_runtime.py  # CodexCliRuntime adapter
|   +-- runtime_factory.py    # create_agent_runtime() factory
|   +-- runner.py      # Orchestration logic
|   +-- model_routing.py      # Phase 1: PAL model-tier routing
|   +-- session.py     # Session state tracking
|   +-- events.py      # Orchestrator events
|   +-- mcp_tools.py   # MCP tool provider for external tools
|   +-- mcp_config.py  # MCP client configuration loading
|
+-- mcp/            # Model Context Protocol integration
|   +-- client/        # MCP client for external servers
|   +-- server/        # MCP server exposing Ouroboros
|   +-- tools/         # Tool definitions and registry
|   +-- resources/     # Resource handlers
|
+-- providers/      # LLM provider adapters
|   +-- base.py        # Provider protocol
|   +-- litellm_adapter.py  # LiteLLM integration
|
+-- persistence/    # Event sourcing and checkpoints
|   +-- event_store.py # Event storage
|   +-- checkpoint.py  # Checkpoint/recovery
|   +-- schema.py      # Database schema
|
+-- observability/  # Logging and monitoring
|   +-- logging.py     # Structured logging
|   +-- drift.py       # Drift measurement
|   +-- retrospective.py  # Automatic retrospectives
|
+-- config/         # Configuration management
+-- cli/            # Command-line interface
```

## Core Concepts

### The Seed

The Seed is the "constitution" of a workflow — an immutable specification with:
- **Goal** — Primary objective
- **Constraints** — Hard requirements that must be satisfied
- **Acceptance Criteria** — Specific criteria for success
- **Ontology Schema** — Structure of workflow outputs
- **Exit Conditions** — When to terminate

**In the normal flow, seeds are auto-generated by the Socratic interview** (`ooo interview` in Claude Code, or via MCP tools). Most users never need to create or edit a seed manually — the interview handles crystallization automatically.

Once generated, the Seed cannot be modified (frozen Pydantic model).

> **Advanced:** For power users who want to hand-craft or edit seed YAML directly, see the [Seed Authoring Guide](guides/seed-authoring.md).

### Result Type

Ouroboros uses a Result type for handling expected failures without exceptions:

```python
result: Result[int, str] = Result.ok(42)
# or
result: Result[int, str] = Result.err("something went wrong")

if result.is_ok:
    process(result.value)
else:
    handle_error(result.error)
```

### Event Sourcing

All state changes are persisted as immutable events in a single SQLite table (`events`) via SQLAlchemy Core:
- **Event types** use dot-notation past tense (e.g., `orchestrator.session.started`, `orchestrator.session.completed`)
- **Append-only** — events can never be modified or deleted
- **Unit of Work** pattern groups events + checkpoint into atomic commits
- **Replay** capability — reconstruct any session by replaying its events

Enables:
- Full audit trail
- Checkpoint/recovery (3-level rollback depth, 5-minute periodic checkpointing)
- Session resumption
- Retrospective analysis

**Event Schema:**
- Single `events` table with columns: `id` (UUID), `aggregate_type`, `aggregate_id`, `event_type`, `payload` (JSON), `timestamp`, `consensus_id`
- 5 indexes: `aggregate_type`, `aggregate_id`, `(aggregate_type, aggregate_id)` composite, `event_type`, `timestamp`

### Security Limits

Input validation constants for DoS prevention (defined in `core/security.py`):

| Constant | Value | Purpose |
|----------|-------|---------|
| MAX_INITIAL_CONTEXT_LENGTH | 50,000 chars | Interview input limit |
| MAX_USER_RESPONSE_LENGTH | 10,000 chars | Interview response limit |
| MAX_SEED_FILE_SIZE | 1,000,000 bytes | Seed YAML file size cap |
| MAX_LLM_RESPONSE_LENGTH | 100,000 chars | LLM response truncation |

### Drift Control

Drift measurement tracks how far execution has strayed from the original Seed:
- Drift score 0.0 - 1.0
- Automatic retrospective every N cycles
- High drift triggers re-examination of the Seed

## Runtime Abstraction Layer

Ouroboros decouples workflow orchestration from the agent runtime that executes
tasks. The runtime abstraction layer allows different AI coding tools to serve
as runtime backends while the core engine (event sourcing, six-phase pipeline,
evaluation) remains unchanged.

### Architecture overview

```
                          ┌──────────────────────────┐
                          │   Orchestrator / Runner   │
                          │  (runtime-agnostic core)  │
                          └────────────┬─────────────┘
                                       │ uses AgentRuntime protocol
                          ┌────────────┴─────────────┐
                          │      RuntimeFactory       │
                          │  create_agent_runtime()   │
                          └────┬──────────┬──────┬───┘
                               │          │      │
              ┌────────────────┘          │      └────────────────┐
              ▼                           ▼                       ▼
  ┌─────────────────────┐   ┌─────────────────────┐   ┌─────────────────────┐
  │  ClaudeAgentAdapter │   │   CodexCliRuntime    │   │   (future adapter)  │
  │   backend="claude"  │   │   backend="codex"    │   │                     │
  │  session-oriented   │   │   session-oriented   │   │                     │
  └─────────────────────┘   └─────────────────────┘   └─────────────────────┘
```

> Both `ClaudeAgentAdapter` and `CodexCliRuntime` expose the same `AgentRuntime`
> protocol and provide equivalent session-oriented workflow capabilities.
> The orchestrator interacts with each backend exclusively through normalized
> `AgentMessage` / `RuntimeHandle` types — backend-specific communication
> details are fully encapsulated inside the adapters.

### Key abstractions

Every runtime adapter satisfies the `AgentRuntime` protocol (defined in `src/ouroboros/orchestrator/adapter.py`), which requires two methods: `execute_task()` (async streaming) and `execute_task_to_result()` (collected result).

| Type | Purpose |
|------|---------|
| `AgentMessage` | Normalized streaming message (assistant text, tool calls, results) |
| `RuntimeHandle` | Backend-neutral frozen dataclass for session resume/observe/terminate |
| `TaskResult` | Collected outcome of a completed task execution |

The orchestrator never inspects backend-specific internals — each adapter maps its native events into these shared types.

Codex CLI and OpenCode require an owned, captured process tree and confirmed
leader exit before reporting successful termination. Copilot CLI, Gemini CLI,
Antigravity CLI, Goose CLI, Grok CLI, Megacode and Zcode inherit Codex CLI's
`_terminate_process` and therefore share this stricter cleanup requirement.
Copilot ACP's read-only CLI fallback also inherits it; the ACP transport's own
termination path instead closes its client without this process-tree proof.
This scope concerns those CLI timeout and cancellation paths, not every
provider adapter.

If cleanup cannot be confirmed, a live handle's `terminate()` returns false and
observation reports `termination_unconfirmed`; this is not proof that the
process is gone. Rebinding an OpenCode handle refreshes its live lifecycle
state without replacing a terminal state or an unconfirmed cleanup receipt.
If the leader has already exited without a confirmed tree receipt, the handle
does not promise it can rediscover or terminate remaining descendants. This
does not establish bounded termination for every runtime or execution path.

Native Windows currently has no supported process-table ownership proof in
`worker_process_tree`: non-POSIX capture produces no owned members. These
strict cleanup paths therefore cannot confirm termination on native Windows,
even if best-effort cleanup stops the leader. Timeouts report
`termination_confirmed: false`, and bound handle observations retain
`termination_unconfirmed`. This conservative result does not mean cleanup
necessarily failed; it means tree ownership and exit were not proved. Native
Windows termination has not been verified by the POSIX tests, and confirmation
must not be weakened to treat an empty capture as success.

### Interview calibration control turns

Unfamiliar terminology must not force a user to guess at a requirements decision.
`ooo idk <evidence>` adjusts the current conversation's explanation level while
preserving the interview's decisions, ambiguity checks, and closure gates.
It carries one overall `foundational`, `working`, or `fluent` level plus explicit
unknown terms; it is not a per-domain proficiency model or a permanent profile.

`InterviewSessionTransition` in `orchestrator/interview_session.py` owns command
classification, MCP arguments, and returned runtime metadata. The shared
dispatcher and every direct runtime interceptor use this same contract:

| Turn | MCP arguments | State effect |
|------|---------------|--------------|
| Start | `initial_context`, optional `interview_calibration` | Attach the returned interview session ID |
| Answer | `session_id`, `answer`, optional `interview_calibration` | Advance only after a real answer |
| Calibrate | `calibration_input`, optional `session_id`; never `answer` | Replace calibration and rephrase the same pending question |
| Resume | `session_id`, optional `interview_calibration`; no answer | Retain the current pending round |

Calibration can precede the first interview. Later results that return only a
session ID retain the calibration, native runtime identity, and unrelated
metadata. The bounded payload lives only in the active `RuntimeHandle` and is
removed by durable serialization; loading a saved session requires recalibration.
Claude/plugin clients relay `meta.interview_calibration` into subsequent MCP
calls as `interview_calibration`, as specified by the canonical `idk` and
`interview` skills. The server does not persist a user profile.

The engine extension is optional: legacy `ask_next_question(state)` engines
remain supported, and engines without `rephrase_pending_question` return the
unchanged question. Provider errors, raised exceptions, and empty rephrases also
return calibration with `question_rephrased=false` and explicitly state that
the pending question is unchanged. Cancellation propagates after resource cleanup.
Neither successful rephrasing nor fallback writes an answer to interview state.

The runtime sequence tests live in `tests/unit/orchestrator/test_interview_session.py`;
engine/fallback, inference, PM composition, and packaging contracts live in their
owning MCP, calibration, Big Bang, and skill suites. Structured choices and the
broader novice-friendly presentation work in #1638 remain separate from this
wording control turn.

### Shipped adapters

The canonical backend names, registered aliases, concrete adapters, and source
modules are listed below. The two `_mcp` entries are internal leader-driven
worker transports; the remaining entries are user-selectable runtimes.

| Backend | Adapter / transport | Registered aliases | Module |
|---------|---------------------|--------------------|--------|
| `claude` | `ClaudeAgentAdapter` | `claude_code` | `src/ouroboros/orchestrator/adapter.py` |
| `codex` | `CodexCliRuntime` | `codex_cli` | `src/ouroboros/orchestrator/codex_cli_runtime.py` |
| `codex_mcp` | `LeaderDrivenWorkerRuntime` over `codex mcp-server` | `codex_mcp_server` | `src/ouroboros/orchestrator/codex_mcp_runtime.py` |
| `claude_mcp` | `LeaderDrivenWorkerRuntime` over `claude -p --resume` | `claude_worker` | `src/ouroboros/orchestrator/claude_worker_runtime.py` |
| `copilot` | `CopilotCliRuntime` | `copilot_cli` | `src/ouroboros/orchestrator/copilot_cli_runtime.py` |
| `gemini` | `GeminiCLIRuntime` | `gemini_cli` | `src/ouroboros/orchestrator/gemini_cli_runtime.py` |
| `megacode` | `MegacodeRuntime` | `megacode_cli` | `src/ouroboros/orchestrator/megacode_runtime.py` |
| `zcode` | `ZcodeCLIRuntime` | `zcode_cli` | `src/ouroboros/orchestrator/zcode_cli_runtime.py` |
| `hermes` | `HermesCliRuntime` | `hermes_cli` | `src/ouroboros/orchestrator/hermes_runtime.py` |
| `kiro` | `KiroAgentAdapter` | `kiro_cli` | `src/ouroboros/orchestrator/kiro_adapter.py` |
| `opencode` | `OpenCodeRuntime` | `opencode_cli` | `src/ouroboros/orchestrator/opencode_runtime.py` |
| `goose` | `GooseCliRuntime` | `goose_cli` | `src/ouroboros/orchestrator/goose_runtime.py` |
| `pi` | `PiRuntime` | `pi_cli` | `src/ouroboros/orchestrator/pi_runtime.py` |
| `omp` | `OmpRuntime` | `omp_cli` | `src/ouroboros/orchestrator/omp_runtime.py` |
| `gjc` | `GjcRuntime` | `gajae-code`, `gajae_code` | `src/ouroboros/orchestrator/gjc_runtime.py` |
| `antigravity` | `AntigravityCLIRuntime` | `agy` | `src/ouroboros/orchestrator/antigravity_cli_runtime.py` |
| `vibe` | `VibeCliRuntime` | `vibe_cli` | `src/ouroboros/orchestrator/vibe_cli_runtime.py` |
| `grok` | `GrokCliRuntime` | `grok_cli`, `grok_build` | `src/ouroboros/orchestrator/grok_cli_runtime.py` |
| `host` | Host-dispatch runtime bridge | `host_dispatch` | `src/ouroboros/orchestrator/host_dispatch.py` |

`PiRuntime` and `OmpRuntime` drive their CLIs in JSON mode with skill dispatch,
session resumption, and JSONL event normalization. For LLM-only flows such as
interview and seed extraction, `PiLLMAdapter`
(`src/ouroboros/providers/pi_llm_adapter.py`) and `OmpLLMAdapter`
(`src/ouroboros/providers/omp_llm_adapter.py`) provide structured responses
through prompt instructions and adapter-side extraction/validation; these
CLIs have no native `--output-schema` flag. `CopilotCliLLMAdapter`
(`src/ouroboros/providers/copilot_cli_adapter.py`) provides the Copilot LLM
surface, including live model discovery and model-name normalization.

> Each runtime has different tool sets, permission models, and streaming
> semantics. Ouroboros normalizes these differences at the adapter boundary,
> but feature parity is not guaranteed across runtimes.

### Runtime factory

`create_agent_runtime()` in `src/ouroboros/orchestrator/runtime_factory.py`
resolves canonical names and aliases from
`src/ouroboros/backends/capabilities.py`, then dispatches through
`src/ouroboros/backends/factory_registry.py`. Runtime selection uses this order:

1. Explicit `backend=` parameter
2. `OUROBOROS_AGENT_RUNTIME` environment variable
3. Legacy `OUROBOROS_RUNTIME` environment variable
4. `orchestrator.runtime_backend` in `~/.ouroboros/config.yaml`
5. Default `claude` runtime

The public CLI additionally maps `claude-sdk` and `claude_sdk` to `claude`, and
`claude-cli` to the internal `claude_mcp` transport. Those package-profile
spellings are defined in `src/ouroboros/package_profiles.py`; all other aliases
are the registered aliases in the table above.

### Copilot ACP transport

The existing `copilot` factory selects `CopilotCliRuntime` by default or
`CopilotAcpRuntime` when `orchestrator.copilot_transport=acp`. This is not another
backend enum or an LLM adapter: LLM-only flows keep `CopilotCliLLMAdapter`.

```text
CopilotAcpRuntime → CopilotAcpClient → copilot --acp --stdio
  → CopilotAcpEventTranslator → AgentMessage
  → project_runtime_message → ExecutionEventEmitter → existing EventStore
  → live consumers, task history, replay
```

ACP-specific process/RPC, permission, and translation code lives under
`src/ouroboros/copilot/acp_*.py`. Each invocation owns a fresh process/session.
The sequential runner and parallel executor share a progress-emission policy
that preserves every text delta and tool progress event rather than sampling
deltas every tenth message. Projection keeps exact delta whitespace, tool IDs,
available parent/agent correlation, command exit codes, and transport metadata.
Private thought chunks never enter the normalized event stream.

Cancellation sends ACP cancel before process cleanup. Native session resume is
not supported; persisted history remains replayable. Pre-prompt fallback is
limited to read-only/tool-less envelopes and never hides authentication failures
or replays a submitted prompt. See the [ACP runtime guide](runtime-guides/copilot-acp.md)
for the wire contract, permissions, diagnostics, and supported boundaries.

For API details, see the source in `src/ouroboros/orchestrator/adapter.py`. For contributing a new runtime adapter, see [Contributing](contributing/).

## Integration Points

### MCP (Model Context Protocol)

Ouroboros functions as a **bidirectional MCP Hub**:

- **Server mode** (`ouroboros mcp serve`) — Exposes tools (`ouroboros_execute_seed`, `ouroboros_session_status`, `ouroboros_query_events`) to Claude Desktop and other MCP clients
- **Client mode** (`ouroboros run --mcp-config mcp.yaml`) — Discovers and consumes tools from external MCP servers (filesystem, GitHub, databases, etc.), merged with built-in tools

Tool precedence: built-in tools win over MCP tools; first MCP server in config wins for duplicates.

### LiteLLM

All LLM calls go through LiteLLM for provider abstraction (100+ models), automatic retries, cost tracking, and streaming support.

## Design Principles

1. **Frugal First** - Start with the cheapest option, escalate only when needed
2. **Immutable Direction** - The Seed cannot change; only the path to achieve it adapts
3. **Progressive Verification** - Cheap checks first, expensive consensus only at gates
4. **Lateral Over Vertical** - When stuck, change perspective rather than try harder
5. **Event-Sourced** - Every state change is an event; nothing is lost

## Extension Points

- **Skills** — Add YAML-defined skills in `skills/` with magic prefix detection and tool declarations
- **Agents** — Add bundled specialist prompts in `src/ouroboros/agents/`; use `OUROBOROS_AGENTS_DIR` for explicit local overrides
- **MCP integration** — Bidirectional: expose Ouroboros tools as an MCP server, or consume external MCP servers during execution
- **Runtime adapters** — Implement the `AgentRuntime` protocol and register in the runtime factory

## Error Handling & Recovery

Ouroboros handles errors through four categories: validation errors (invalid seeds), execution errors (agent failures/timeouts), system errors (network/resource), and business errors (ambiguity > 0.2, stagnation). Recovery mechanisms include session replay from checkpoints, agent respawn, tier escalation, and persona switching.

## Configuration

For environment variables, `config.yaml` schema, and all configuration options, see **[config-reference.md](config-reference.md)**.

---

> For install instructions and first-run onboarding, see **[Getting Started](getting-started.md)**.
> For backend-specific configuration, see the [Claude Code](runtime-guides/claude-code.md), [Codex CLI](runtime-guides/codex.md), [OpenCode](runtime-guides/opencode.md), [Hermes](runtime-guides/hermes.md), [Gemini](runtime-guides/gemini.md), [Kiro CLI](runtime-guides/kiro.md), [GitHub Copilot CLI](runtime-guides/copilot.md), [Pi CLI](runtime-guides/pi.md), and [OMP CLI](runtime-guides/omp.md) references.
