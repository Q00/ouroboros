# Contributing to Ouroboros

Thank you for your interest in contributing to Ouroboros! This guide covers everything you need to get started.

## Table of Contents

- [Quick Setup](#quick-setup)
- [Development Workflow](#development-workflow)
- [Review Boundary Contract](#review-boundary-contract)
- [Ways to Contribute](#ways-to-contribute)
- [Development Environment](#development-environment)
- [Code Style Guide](#code-style-guide)
- [Commit Message Convention](#commit-message-convention)
- [Release Maintenance](#release-maintenance)
- [Project Structure](#project-structure)
- [Key Patterns](#key-patterns)
- [Documentation Coverage](#documentation-coverage)
  - [CLI Commands → Doc Mapping](#cli-commands--doc-mapping)
  - [Orchestrator → Doc Mapping](#orchestrator--doc-mapping)
  - [Capability Graph → Doc Mapping](#capability-graph--doc-mapping)
  - [Configuration → Doc Mapping](#configuration--doc-mapping)
  - [Evaluation Pipeline → Doc Mapping](#evaluation-pipeline--doc-mapping)
  - [TUI Source → Doc Mapping](#tui-source--doc-mapping)
  - [Skills / Plugin → Doc Mapping](#skills--plugin--doc-mapping)
  - [New Command or Flag Checklist](#new-command-or-flag-checklist)
  - [New Runtime Backend Checklist](#new-runtime-backend-checklist)
  - [Documentation Issue Severity Rubric](#documentation-issue-severity-rubric)
  - [Documentation Decay Detection](#documentation-decay-detection)
- [Contributor Docs](#contributor-docs)
- [Code of Conduct](#code-of-conduct)

---

## Quick Setup

> **First time?** See [Getting Started](./docs/getting-started.md) for full install options (Claude Code plugin, pip, or from source).

**Dev setup (from source):**

```bash
git clone https://github.com/Q00/ouroboros && cd ouroboros
uv sync
uv run ouroboros --version   # verify
uv run pytest tests/unit/ -q # run tests
```

> **`uv sync` is not the whole loop.** The checked-in `.mcp.json` points at the
> **published PyPI package**, so a clone that you edit is not the code your
> client runs. Before your first change, read
> [The Development Loop](./docs/contributing/developing.md) — it covers pointing
> the tooling at your working tree, where config and state live, and the fastest
> way to verify each kind of change.

**Requirements**: Python >= 3.12, [uv](https://github.com/astral-sh/uv). LiteLLM-bearing profiles support Python 3.12-3.13.

This repository's `.python-version` defaults source checkouts to **stable Python 3.14** for local development. Core and non-LiteLLM contributor environments support Python 3.12-3.14. LiteLLM-bearing environments support Python 3.12-3.13; examples prefer Python 3.13 without making it the minimum.

For the CI contributor profile, select the MCP 2 server and LiteLLM test groups explicitly:

```bash
uv sync --python 3.13 --dev --group mcp-test --group litellm-test
uv run --python 3.13 --no-sync ouroboros --version
uv run --python 3.13 --no-sync pytest tests/unit/test_dependencies_configured.py -q
```

The last command is a dependency-profile smoke test; run the relevant test modules from the development workflow before submitting a change. `--no-sync` keeps subsequent commands in the selected profile.

Do not use `--all-extras`: it selects the intentionally conflicting MCP 1.x application and MCP 2 server profiles together. Claude SDK tests use `--extra claude-sdk` in a separate environment, without `--group mcp-test` or `--extra mcp`. Python 3.14 contributor environments can use `--group mcp-test` but must omit `--group litellm-test`.

---

## Development Workflow

### 1. Find or Create an Issue

- Check [GitHub Issues](https://github.com/Q00/ouroboros/issues) for open tasks
- For new features, open an issue first to discuss the approach
- Label your issue with appropriate tags: `bug`, `enhancement`, `documentation`, etc.
- Treat actionable issues as structured work artifacts, not casual notes. See [Issue Quality Policy](./docs/contributing/issue-quality-policy.md).

### 2. Branch

```bash
git checkout -b feat/your-feature   # for new features
git checkout -b fix/your-bugfix     # for bug fixes
git checkout -b docs/your-changes   # for documentation
```

### 3. Code

- Follow the project structure (see [Architecture for Contributors](./docs/contributing/architecture-overview.md))
- Use frozen dataclasses or Pydantic models for data
- Use the `Result[T, E]` type instead of exceptions for expected failures
- Write tests alongside your code

### 4. Test

```bash
# Full unit test suite
uv run pytest tests/unit/ -v

# Specific module
uv run pytest tests/unit/evaluation/ -v

# With coverage
uv run pytest tests/unit/ --cov=src/ouroboros --cov-report=term-missing
```

See [Testing Guide](./docs/contributing/testing-guide.md) for more details.

### 5. Lint and Format

```bash
# Check
uv run ruff check src/ tests/
uv run ruff format --check src/ tests/

# Auto-fix
uv run ruff check --fix src/ tests/
uv run ruff format src/ tests/

# Type check
uv run mypy src/ouroboros

# ooo auto product boundary check (Q00/ouroboros#725)
python3 scripts/check-auto-boundary.py
```

The last command enforces that the `ooo auto` core source files do
not introduce domain-specific keywords (`github`, `pull_request`,
`jira`, `slack`, …). Domain workflows belong in UserLevel plugins,
not in `ooo auto`. The CI workflow `ooo-auto-boundary` runs the same
check on every PR.

Coverage is the union of (a) every `*.py` under `src/ouroboros/auto/`
and (b) `src/ouroboros/cli/commands/auto.py`, so any new module added
under the auto package is scanned automatically. Forbidden keywords
are matched as case-insensitive substrings, which catches realistic
identifier forms such as `GitHubClient`, `github_client`, `JiraIssue`,
or `SlackNotifier`. The script also fails loud if a load-bearing
anchor file (declared in `ANCHOR_FILES` inside the script) is missing,
so a refactor that renames or removes one of those files cannot
silently strip enforcement coverage — update `ANCHOR_FILES` in the
same PR.

If a forbidden keyword is genuinely necessary on a line (rare),
append `# domain-keyword-allowed: <reason>` and include rationale in
the PR description.

### 6. Submit PR

`main` is protected — direct pushes are rejected for everyone, owner included.
Every change lands through a squash-merged PR.

- Write a clear PR description explaining **what** and **why**
- Include the structured boundary required by [Review Boundary Contract](#review-boundary-contract)
- Reference the related issue (e.g., `Closes #123`, or a plain `Refs #123`) —
  the `Issue link present` gate requires it
- Ensure all tests pass and linting is clean
- Wait for code review and address feedback

Four checks are required to merge (`Ruff Lint`, `MyPy Type Check`,
`Test Python 3.12`, `Bridge TypeScript`), and several more fire conditionally
on the paths you touched. Every gate, its local reproduction command, and its
legitimate escape hatch are documented in
[CI Gates and Branch Protection](./docs/contributing/ci-gates.md).

`ouroboros-agent[bot]` ties each review verdict to the commit it checked. It
grades your PR against the linked issue's requirements and reproduces the
defects it reports. Confirm the applicable verdict belongs to the current head,
then read
[Review Conventions](./docs/contributing/review-conventions.md) before your first
push — most review rounds are lost to objections you can preempt.

### Release Maintenance

Before creating a release tag, synchronize every version-bearing plugin artifact in the release commit:

```bash
python scripts/sync-plugin-version.py --write --version 0.50.7
python scripts/sync-plugin-version.py --require-canonical --version 0.50.7
git diff --check
```

The metadata change must be committed before the tag exists, and because `main`
is protected it can only get there through a PR. Squash-merging mints a new
commit SHA, so create `v0.50.7` on the **merged** `main` commit — tagging the
pre-merge commit produces a tag that points at a commit `main` never contained:

```bash
git checkout main && git pull origin main --ff-only
git tag -a v0.50.7 -m "Release v0.50.7" && git push origin v0.50.7
```

The tag-triggered release workflow repeats the read-only check and refuses to build when the tag version and tracked metadata differ. It also owns the PyPI publish — never run `uv publish` locally.

The full sequence, including the release-notes convention, is in
[CI Gates and Branch Protection](./docs/contributing/ci-gates.md#releases).

---

## Review Boundary Contract

Review speed depends on whether the PR boundary is explicit. A focused PR gives contributors, review bots, and maintainers the same contract to evaluate. Every PR that changes code, documentation, or operational guidance MUST define the following before implementation and keep it current in the PR description:

| Boundary field | Required declaration |
|----------------|----------------------|
| User problem | One concrete user problem the PR solves |
| Promised contract | Supported inputs, preconditions, execution conditions, observable behavior, and invariants |
| Implementation boundary | Existing subsystems and components changed, data or security boundaries crossed, and the current owner |
| Non-goals | Unsupported inputs or conditions and related risks intentionally excluded from this PR |
| Evidence | Reproduction steps or tests that prove each promised behavior under the declared conditions |

The declared boundary narrows implementation scope; it MUST NOT waive an existing public or repository contract, an approved issue or RFC requirement, or a maintainer decision. If a proposed non-goal conflicts with one of those baseline obligations, the contributor MUST ask the maintainer to approve a scope change or revisit the RFC before implementation.

Do not begin from an unsupported solution assumption and then absorb every lifecycle, rollback, concurrency, or authority concern that follows from it. If implementation reveals a new subsystem or ownership boundary, stop and let a maintainer decide whether the PR expands, splits, or returns to RFC discussion.

### Responsibilities

- **Contributor**: declares the contract and boundary, keeps the implementation inside them, and does not silently widen either while addressing review feedback.
- **Review bot or reviewer**: blocks only direct contract violations and immediate user-data or security risks. A valid risk outside the declared boundary becomes a follow-up only when it has a named owner.
- **Maintainer**: decides whether a proposed subsystem, ownership change, or scope expansion belongs in the current PR, a follow-up PR, or a revised RFC.

### Five-question review rubric

Every finding MUST answer these questions with evidence:

1. Does the finding reproduce under the inputs and execution conditions promised by the PR?
2. Does the finding violate the contract promised by the PR?
3. Would resolving it require a new subsystem or a new ownership boundary?
4. Can the original user problem be solved without the subsystem introduced by the PR?
5. If the scope is split, does an immediate user-data or security risk remain?

Apply outcomes in this order:

| Evidence | Review outcome |
|----------|----------------|
| Questions 1 and 2 are **yes** | **Changes Requested**. The finding is reproducible inside the promised boundary and breaks the PR contract. |
| Question 5 is **yes**, but resolving the direct risk does not require a new subsystem or owner | **Changes Requested**. Immediate user-data and security risks introduced by the PR are blockers. |
| Questions 3 and 5 are **yes** | **Stop the PR and revisit the RFC with a maintainer**. The safe fix requires scope or ownership that the current PR cannot decide. |
| Questions 3 and 4 are **yes**, and question 5 is **no** | **Owned follow-up**. Create or link a follow-up issue or PR with a named owner; it is not a blocker once the current contract is satisfied. |
| The finding does not reproduce inside the declared conditions, or question 2 is **no** | **Not a blocker**. Record it only as an owned follow-up when it is independently valid and actionable. |

Severity alone does not decide whether a review comment blocks a PR. Boundary, contract impact, and immediate risk do.

### Why unstructured boundaries create review loops

```mermaid
flowchart LR
    A[Small user problem] --> B[Unsupported solution assumption]
    B --> C[New lifecycle ownership]
    C --> D[Rollback requirement]
    C --> E[Concurrency requirement]
    C --> F[Filesystem authority requirement]
    D --> G[PR scope expands]
    E --> G
    F --> G
    G --> H[New review blockers repeat]
```

### Preferred flow

```mermaid
flowchart LR
    A[Small user problem] --> B[Declare inputs, conditions, and contract]
    B --> C[Declare subsystem, ownership, and non-goals]
    C --> D[Implement the smallest contract-satisfying change]
    D --> E[Prove behavior under declared conditions]
    E --> F{Five-question review}
    F -->|Q1 + Q2| G[Changes Requested]
    F -->|Q3 + Q4 and not Q5| H[Owned follow-up]
    F -->|Q3 + Q5| I[Stop and revisit RFC]
```

---

## Ways to Contribute

### Bug Reports

Found a bug? Please open an issue with:

1. **Clear title**: Summarize the bug
2. **Impact**: Explain what is blocked or broken
3. **Description**: Steps to reproduce, expected vs actual behavior
4. **Acceptance criteria**: State what will be true once fixed
5. **Environment**: Python version, OS, `uv run ouroboros --version`
6. **Logs**: Relevant error messages or stack traces

See the [Issue Quality Policy](./docs/contributing/issue-quality-policy.md) for the full bug issue standard.

````markdown
## Summary
[What is broken]

## Impact
[Why this matters]

## Steps to Reproduce
1. Run `ooo interview "test"`
2. Enter X when prompted
3. Observe error

## Expected Behavior
[What should happen]

## Actual Behavior
[What happens instead]

## Acceptance Criteria for Fix
- [ ] [Condition that proves the bug is fixed]

## Environment
- Python: 3.12+
- Ouroboros: v0.9.0
- OS: macOS 15.2

## Logs
```
[paste error output]
```
````

### Feature Proposals

Have an idea? Open an issue only when it is structured enough to act on.

Feature issues should be written in a **PRD-lite** format with:

1. **Problem**: What problem exists today?
2. **Why now**: Why is this worth doing now?
3. **User / persona**: Who is affected?
4. **Current vs desired behavior**: What changes?
5. **Constraints and non-goals**: What boundaries matter?
6. **Acceptance criteria**: What would make this done?

If the idea is still fuzzy, use GitHub Discussions or Discord first, then turn it into a structured issue.

See the [Issue Quality Policy](./docs/contributing/issue-quality-policy.md) for the full feature issue standard.

### Pull Requests

When submitting a PR:

1. **Boundary declared**: State the user problem, promised contract, implementation boundary, non-goals, and evidence required by [Review Boundary Contract](#review-boundary-contract)
2. **Small, focused changes**: One logical change per PR
3. **Tests included**: New observable behavior needs contract-level tests
4. **Docs updated**: Update relevant documentation
5. **Clean history**: Squash commits before submitting if needed

### Documentation

Help improve docs by:

- Fixing typos and unclear explanations
- Adding examples to existing features
- Translating documentation (if you speak multiple languages)
- Creating tutorials or guides

When reporting or fixing a documentation problem, apply the [Documentation Issue Severity Rubric](#documentation-issue-severity-rubric): use the existing `documentation` label and add a `**Severity:** critical/high/medium/low` line so maintainers can triage and prioritise correctly.

### Code Review

Review open PRs using the [five-question review rubric](#five-question-review-rubric):

- Request changes only for contract violations or immediate user-data or security risks
- Move valid out-of-boundary risks to an owned follow-up instead of expanding the PR
- Escalate new subsystem or ownership requirements to a maintainer when they also carry immediate risk
- Suggest non-blocking improvements without presenting them as merge requirements

---

## Development Environment

### Environment Setup

```bash
# Copy environment template
cp .env.example .env

# Edit .env with your API keys
# Required: ANTHROPIC_API_KEY or OPENAI_API_KEY
```

### Running Tests

```bash
# Unit tests (fast, no network)
uv run pytest tests/unit/ -v

# Integration tests (requires MCP server)
uv run pytest tests/integration/ -v

# E2E tests (full system)
uv run pytest tests/e2e/ -v

# Skip slow tests for fast iteration
uv run pytest tests/ --ignore=tests/unit/mcp --ignore=tests/integration/mcp --ignore=tests/e2e
```

### Testing Specific Features

```bash
# TUI tests
uv run pytest tests/ --ignore=tests/unit/mcp --ignore=tests/integration/mcp --ignore=tests/e2e -k "tui or tree"

# Evaluation pipeline
uv run pytest tests/unit/evaluation/ -v

# Orchestrator
uv run pytest tests/unit/orchestrator/ -v
```

### Pre-commit Hooks (Optional)

```bash
# Install pre-commit hooks
uv run pre-commit install

# Hooks run automatically on git commit
# Manual run:
uv run pre-commit run --all-files
```

---

## Code Style Guide

### Formatting

- **Line length**: 100 characters
- **Quotes**: Double quotes for strings
- **Indentation**: 4 spaces (no tabs)
- **Tool**: Ruff (auto-formats on save)

```bash
# Format code
uv run ruff format src/ tests/
```

### Type Checking

- **Tool**: mypy (Python 3.12 target)
- **Missing imports**: Ignored (`ignore_missing_imports = true`)
- See `pyproject.toml [tool.mypy]` for the full configuration

```bash
# Type check
uv run mypy src/ouroboros
```

### Linting

Ruff enforces:
- Pycodestyle (E, W)
- Pyflakes (F)
- isort (I)
- flake8-bugbear (B)
- flake8-comprehensions (C4)
- pyupgrade (UP)
- flake8-unused-arguments (ARG)
- flake8-simplify (SIM)

```bash
# Lint
uv run ruff check src/ tests/
```

### Python Version

- **Minimum supported**: Python 3.12
- **Test matrix**: Python 3.12, 3.13, and 3.14 for core/non-LiteLLM profiles; Python 3.12 and 3.13 for LiteLLM-bearing profiles
- **Source-checkout default**: `.python-version` selects stable Python 3.14 for local development
- Use `uv sync --python 3.13 --dev --group mcp-test --group litellm-test` before `uv run --python 3.13 --no-sync ...` for the LiteLLM-bearing CI contributor profile. Keep the Claude SDK profile separate. Python 3.12 remains supported for lower-bound validation.
- Use modern Python features (type unions `|`, match statements, etc.)

---

## Commit Message Convention

We follow a simplified semantic commit format:

```
<type>(<scope>): <subject>

[optional body]
```

### Types

| Type | When to Use |
|------|-------------|
| `feat` | New feature |
| `fix` | Bug fix |
| `docs` | Documentation changes |
| `chore` | Build, tooling, dependency updates |
| `refactor` | Code refactoring (no behavior change) |
| `test` | Test changes |
| `perf` | Performance improvements |

### Scopes

Common scopes: `cli`, `tui`, `evaluation`, `orchestrator`, `mcp`, `plugin`, `core`

### Examples

```bash
# Feature
git commit -m "feat(evaluation): add consensus trigger for seed drift > 0.3"

# Bug fix
git commit -m "fix(tui): resolve crash when AC tree is empty"

# Docs
git commit -m "docs: update CLI reference with new flags"

# Refactor
git commit -m "refactor(orchestrator): extract parallel execution to separate module"
```

### Body (Optional)

For complex changes, add a body explaining the **why**:

```bash
git commit -m "feat(evaluation): add stage 3 consensus trigger

This enables multi-model voting when:
- Seed is modified during execution
- Ontology evolves significantly
- Drift score exceeds 0.3

Closes #42"
```

---

## Project Structure

```
src/ouroboros/
  core/          # Foundation: Result type, Seed, errors, context
  bigbang/       # Phase 0: Interview and seed generation
  routing/       # Phase 1: PAL Router (model tier selection)
  execution/     # Phase 2: Double Diamond execution
  resilience/    # Phase 3: Stagnation detection, lateral thinking
  evaluation/    # Phase 4: Three-stage evaluation pipeline
  secondary/     # Phase 5: TODO registry
  orchestrator/  # Runtime abstraction and orchestration
  providers/     # LLM provider adapters (LiteLLM)
  persistence/   # Event sourcing, checkpoints
  tui/           # Terminal UI (Textual)
  cli/           # CLI commands (Typer)
  mcp/           # Model Context Protocol server/client
  config/        # Configuration management

tests/
  unit/          # Fast, isolated tests (no network, no DB)
  integration/   # Tests with real dependencies
  e2e/           # End-to-end CLI tests
  fixtures/      # Shared test data

.claude-plugin/  # Plugin definitions (skills, agents, hooks)
  agents/        # Custom agent prompts
  skills/        # Plugin skill definitions
  hooks/         # Plugin hooks
```

---

## Key Patterns

Detailed explanations: [Key Patterns](./docs/contributing/key-patterns.md)

### Result Type for Error Handling

```python
from ouroboros.core.types import Result

def validate_score(score: float) -> Result[float, ValidationError]:
    if 0.0 <= score <= 1.0:
        return Result.ok(score)
    return Result.err(ValidationError(f"Score {score} out of range"))

# Consume
result = validate_score(0.85)
if result.is_ok:
    process(result.value)
else:
    log_error(result.error.message)
```

### Frozen Dataclasses

```python
from dataclasses import dataclass

@dataclass(frozen=True, slots=True)
class CheckResult:
    check_type: CheckType
    passed: bool
    message: str
```

### Event Sourcing

```python
# Events are immutable and append-only
event = create_stage1_completed_event(execution_id="exec_123", ...)
await event_store.append(event)
```

### Protocol Classes

```python
from typing import Protocol

@runtime_checkable
class ExecutionStrategy(Protocol):
    def get_tools(self) -> list[str]: ...
```

---

## Documentation Coverage

This section defines **which documentation files must be updated when a specific source file or code path changes**. Reviewers should verify that all relevant doc files are updated before merging any PR that touches the listed source paths.

The mapping itself lives in one place, [`docs/doc-map.yml`](./docs/doc-map.yml): each entry lists source globs, the docs that describe them, and what to check. On every pull request the advisory `doc-impact (advisory)` job lists the mapped docs whose sources changed while the docs did not; it never blocks a merge (see [CI Gates](./docs/contributing/ci-gates.md#doc-impact-advisory-doc-impactyml)). Reproduce it locally with `uv run python3 scripts/check-doc-impact.py --base origin/main`, and check the map with `--validate`. Change the map in the same PR that adds, moves, or removes a mapped source or doc.

### Source of Truth

The authoritative implementation directories are:

| Directory | What it controls |
|-----------|-----------------|
| `src/ouroboros/cli/commands/` | All user-facing CLI commands and flags |
| `src/ouroboros/orchestrator/` | Orchestrator runtime, session management, parallel execution |
| `src/ouroboros/config/` | Configuration schema and defaults |

---

### CLI Commands → Doc Mapping

Which docs describe each file under `src/ouroboros/cli/commands/`, and what to
check in them, is recorded in [`docs/doc-map.yml`](./docs/doc-map.yml).

---

### Orchestrator → Doc Mapping

The docs for each source under `src/ouroboros/orchestrator/`, and for the
execution sandbox under `src/ouroboros/runtime/`, are recorded in
[`docs/doc-map.yml`](./docs/doc-map.yml).

**Runtime availability rule**: If `create_agent_runtime()` raises `NotImplementedError` for a backend, that backend **must not** appear in docs as a working option. Runtime backend availability is registry-owned; when `runtime_backend_choices()` or setup support changes, update the runtime capability matrix, setup docs, and per-runtime guide/gap documentation together.

---

### Capability Graph → Doc Mapping

Changes that add, remove, rename, or reinterpret a skill execution capability
must keep the capability graph and generated runtime instructions in sync. The
docs and packaged snapshots to update are recorded in [`docs/doc-map.yml`](./docs/doc-map.yml).

Before submitting a capability graph PR, run the checklist in
[`docs/runtime-guides/skill-capability-guides.md`](./docs/runtime-guides/skill-capability-guides.md#contributor-checklist-for-capability-changes).

---

### Configuration → Doc Mapping

The docs for each config section in `src/ouroboros/config/models.py`, and for
`src/ouroboros/config/loader.py`, are recorded in [`docs/doc-map.yml`](./docs/doc-map.yml).

---

### Evaluation Pipeline → Doc Mapping

The docs for each source under `src/ouroboros/evaluation/` are recorded in
[`docs/doc-map.yml`](./docs/doc-map.yml).

---

### TUI Source → Doc Mapping

The docs for TUI screens and widgets under `src/ouroboros/tui/` are recorded in
[`docs/doc-map.yml`](./docs/doc-map.yml).

> **Note**: TUI key bindings visible in `screens/*.py` (`BINDINGS = [...]`) are user-facing and must be listed in `docs/guides/tui-usage.md`.

---

### Skills / Plugin → Doc Mapping

The docs for `skills/*/SKILL.md`, the bundled agents in `src/ouroboros/agents/`,
the managed Codex rules in `src/ouroboros/codex/ouroboros.md`, and
`src/ouroboros/plugin/` are recorded in [`docs/doc-map.yml`](./docs/doc-map.yml).

> **Note**: Skill definitions under `skills/` are a user-visible surface. Any new skill must be listed in the relevant runtime guide before the PR is merged.

---

### New Command or Flag Checklist

When adding a **new CLI command or flag**, use this checklist before submitting a PR:

- [ ] `docs/cli-reference.md` updated with the new command/flag, its type, default, and at least one example
- [ ] `docs/getting-started.md` updated if the flag changes workflow behavior
- [ ] `docs/getting-started.md` reviewed — update if a common flow is affected
- [ ] `README.md` reviewed — update the quick-start snippet if the new command changes day-1 usage
- [ ] If the feature is a placeholder/stub: docs must include `> **Note**: This feature is not yet implemented.`

### New Runtime Backend Checklist

When adding support for a **new runtime backend** (e.g., new entry in `AgentRuntimeBackend` enum):

- [ ] `docs/runtime-capability-matrix.md` — add a new row
- [ ] `docs/runtime-guides/` — create a new guide file `<runtime>.md`
- [ ] `docs/cli-reference.md` — add the backend name to `--runtime` option description
- [ ] `docs/getting-started.md` — update prerequisites section
- [ ] Remove any `[Not yet available]` or `NotImplementedError` markers once fully shipped

### Documentation Issue Severity Rubric

When a reviewer or contributor identifies a documentation problem, classify it by severity for urgency and triage. Apply the [Review Boundary Contract](#review-boundary-contract) first: severity does not independently decide whether a PR comment blocks.

| Severity | Issue marker | Definition | User Impact | Merge Policy |
|----------|--------------|------------|-------------|--------------|
| **Critical** | `documentation` label + `**Severity:** critical` in the issue/PR body | The documented information is **factually wrong**: a command, flag, path, or option described in the docs does not exist or behaves differently than described. | User follows the docs and **fails** — the command errors, the path is missing, or the flag is rejected. | **Changes Requested** when it reproduces under the PR's declared conditions and violates its contract, or when it creates immediate user-data/security risk. Otherwise use an owned follow-up. |
| **High** | `documentation` label + `**Severity:** high` in the issue/PR body | The documentation is **misleading**: information is technically present but framed in a way that causes confusion, omits a required step, or implies an unimplemented capability. | User follows the docs and **proceeds incorrectly** — they finish the step but reach a wrong state or have false expectations. | Apply the boundary and contract test. Do not block by severity alone; link a named owner for valid out-of-boundary follow-up. |
| **Medium** | `documentation` label + `**Severity:** medium` in the issue/PR body | The documentation has **inconsistent style or terminology** or an ambiguity that does not make the documented path incorrect. | User is mildly confused by inconsistency but can still succeed. | **Non-blocking.** Can merge; assign an owner when follow-up is needed. |
| **Low** | `documentation` label + `**Severity:** low` in the issue/PR body | The documentation has a **minor cosmetic gap** or an edge case missing where another safe documented path exists. | User experiences minor friction at most; no incorrect outcome. | **Non-blocking.** Address opportunistically. |

#### Severity Examples

| Example | Severity | Why |
|---------|----------|-----|
| `docs/cli-reference.md` lists `--foo` flag that does not exist in the source | Critical | User runs the command and gets "no such option" |
| `docs/getting-started.md` omits `uv sync` before `uv run ouroboros` | Critical | User's first command fails with ModuleNotFoundError |
| `opencode` listed as a working `--runtime` value without `[Not yet available]` | High | User configures `--runtime opencode` and gets a confusing `NotImplementedError` |
| `OUROBOROS_AGENT_RUNTIME` written as `OUROBOROS_RUNTIME_BACKEND` in one file | High | User sets the wrong env var and the setting silently has no effect <!-- docs-drift: ignore --> |
| Docs recommend `export OUROBOROS_MAX_PARALLEL=2` but the variable does not exist | High | User sets the variable; parallelism is not actually limited (false expectation) <!-- docs-drift: ignore --> |
| A major config section (`economics:`, `evaluation:`) entirely absent from docs | High | User who needs non-default configuration for that section has no documentation to follow; they omit a required step |
| `claude-code` vs `claude_code` used interchangeably across different docs files | Medium | Minor confusion; both forms resolve correctly in the CLI |
| Section headings use Title Case in some files and Sentence case in others | Medium | Style inconsistency; no functional impact |
| A minor config section (`drift:` thresholds) absent from docs; defaults are safe | Medium | User can operate with defaults; gap only matters for advanced tuning |
| An alternative invocation (`ouroboros tui` bare vs `ouroboros tui monitor`) absent | Low | User can use the documented form; no incorrect outcome |

#### How to Apply the Rubric in PRs

1. **When reviewing a docs-affecting PR**, scan each changed file against the [Documentation Decay Detection](#documentation-decay-detection) checks below and classify any finding using the table above.
2. **When filing a GitHub issue** for a documentation problem, add the existing `documentation` label and include a body line such as `**Severity:** critical`, `**Severity:** high`, `**Severity:** medium`, or `**Severity:** low`.
3. **When writing a PR description** that fixes a documentation problem, state the severity in the PR summary (e.g., _"Fixes documentation severity: critical — `--resume` flag was listed with wrong default"_).
4. **Apply the Review Boundary Contract before severity:** direct contract violations and immediate user-data/security risks require changes; valid risks outside the boundary require a linked follow-up with a named owner; new subsystem or ownership plus immediate risk requires maintainer/RFC escalation.
5. **Track open documentation findings in GitHub issues** with the `documentation` label; do not rely on a separate register file unless one is introduced and kept current.

> **Current open documentation issues** are tracked with the [`documentation`](https://github.com/Q00/ouroboros/issues?q=is%3Aissue+is%3Aopen+label%3Adocumentation) label.

---

### Documentation Decay Detection

Drift that can be detected mechanically is moving into pytest checks under
`tests/unit/docs/`, which run in the required test job. The policy, the
corpus they scan, and what to do when one fails are in
[Docs Freshness](./docs/contributing/docs-freshness.md). Until a check below is
automated there, reviewers should check it by hand:

1. **Flag parity**: Run `ouroboros <cmd> --help` and compare every flag to `docs/cli-reference.md`. Any mismatch is a documentation bug.
2. **Placeholder honesty**: If a command's implementation body is `# Placeholder implementation`, the corresponding doc entry must say `[Placeholder — not yet implemented]`.
3. **Runtime parity**: `claude`, `codex`, and `opencode` are all fully-implemented backends. Any doc that lists a backend as available must have a corresponding runtime guide in `docs/runtime-guides/`.
4. **Config key drift**: After any change to `src/ouroboros/config/models.py`, grep for the changed key name across `docs/` to find stale references.
5. **TUI key bindings**: If `screens/*.py` `BINDINGS` arrays change, verify `docs/guides/tui-usage.md` reflects the new keys.
6. **Skills registry drift**: If a new `skills/<name>/SKILL.md` is added, check that `docs/runtime-guides/codex.md` or the relevant guide mentions it.
7. **Orchestrator new file**: If a new `.py` file is added to `src/ouroboros/orchestrator/`, add an entry for it to [`docs/doc-map.yml`](./docs/doc-map.yml) before the PR is merged, then run `uv run python3 scripts/check-doc-impact.py --validate`.

```bash
# Quick doc-drift scan: compare CLI help output with cli-reference.md
uv run ouroboros init --help
uv run ouroboros run workflow --help
uv run ouroboros config --help
uv run ouroboros status --help

# Find stale config key references
grep -r "opencode_permission_mode\|runtime_backend\|codex_cli_path" docs/

# Check TUI key bindings are documented
grep -rn "BINDINGS" src/ouroboros/tui/screens/ | grep -v "__pycache__"

# List skill definitions to cross-check against runtime guides
ls skills/*/SKILL.md
```

---

## Contributor Docs

- [Architecture Overview](./docs/contributing/architecture-overview.md) - How the system fits together
- [Testing Guide](./docs/contributing/testing-guide.md) - How to write and run tests
- [The Development Loop](./docs/contributing/developing.md) - Run your own code: local MCP, config, state, per-change verification
- [Review Conventions](./docs/contributing/review-conventions.md) - What the review bot demands, and how to preempt a round
- [Key Patterns](./docs/contributing/key-patterns.md) - Core patterns with code examples
- [CI Gates and Branch Protection](./docs/contributing/ci-gates.md) - What CI enforces, how to reproduce it locally, and how releases land
- [Issue Reference Report](./docs/contributing/issue-reference-report.md) - Read-only, manually triggered evidence for issue review
- [Docs Freshness](./docs/contributing/docs-freshness.md) - How docs drift is detected, and what to do when a docs check fails

---

## Getting Help

- **GitHub Issues**: [Report bugs or request features](https://github.com/Q00/ouroboros/issues)
- **GitHub Discussions**: [Ask questions or share ideas](https://github.com/Q00/ouroboros/discussions)
- **Security Reports**: See [SECURITY.md](./SECURITY.md) before reporting vulnerabilities
- **Community Conduct**: See [CODE_OF_CONDUCT.md](./CODE_OF_CONDUCT.md)

---

## Code of Conduct

The canonical community rules live in [CODE_OF_CONDUCT.md](./CODE_OF_CONDUCT.md).

### Our Pledge

We pledge to make participation in our community a harassment-free experience for everyone, regardless of age, body size, disability, ethnicity, gender identity and expression, level of experience, nationality, personal appearance, race, religion, or sexual identity and orientation.

### Our Standards

**Positive behavior includes**:
- Being respectful and inclusive
- Gracefully accepting constructive criticism
- Focusing on what is best for the community
- Showing empathy towards other community members

**Unacceptable behavior includes**:
- Harassment, trolling, or derogatory comments
- Personal or political attacks
- Public or private harassment
- Publishing private information without permission
- Any other conduct which could reasonably be considered inappropriate

### Enforcement

Project maintainers may remove, edit, or reject comments, commits, code, wiki edits, issues, and other contributions that are not aligned with this Code of Conduct.

**Contact**: For any questions or concerns, please open a GitHub issue with the `conduct` label.

---

## License

By contributing to Ouroboros, you agree that your contributions will be licensed under the [MIT License](LICENSE).
