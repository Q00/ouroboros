# Runtime Skill Capability Guides

Issue #1008 moves runtime-specific skill execution guidance out of individual
`SKILL.md` files and into the backend capability registry. Runtime adapters then
consume the rendered guide through the instruction surface they actually own.

## Capability graph contract

The capability graph is the source of truth that maps abstract skill needs to
runtime-specific tool names, prompt instructions, and unsupported behavior.

```
SKILL.md required capabilities
    -> src/ouroboros/backends/capabilities.py
    -> render_backend_skill_capability_guide(<backend>)
    -> runtime-owned instruction artifact
    -> runtime session behavior
```

`SKILL.md` files should describe what a skill needs in runtime-neutral terms
such as `run_lateral_review`. They should not name a specific runtime's prompt
file, CLI flag, or tool spelling unless the skill is explicitly runtime-scoped.
Backend-specific wording belongs in `SkillExecutionCapability` entries in
`src/ouroboros/backends/capabilities.py`.

When the graph changes, contributors must update every generated or
setup-owned surface that exposes the graph. A capability added only to a
`SKILL.md` is not shipped until a maintained runtime can discover it through
its rendered guide or a documented fallback.

## Current coverage

| Runtime | Generated artifact surface | Status |
| --- | --- | --- |
| Codex | Managed rule under `~/.codex/rules/ouroboros.md` | Installed during Codex setup/update via the generated guide renderer. |
| Codex_MCP | Reuses the Codex CLI setup-owned rule surface | Leader-driven worker runtime over `codex mcp-server`; uses the Codex capability guide and is not a separate LLM/interview backend. |
| Hermes | `~/.hermes/skills/autonomous-ai-agents/ouroboros/SKILL_CAPABILITY_GUIDE.md` | Installed with the Hermes skill bundle. |
| Claude | `.claude-plugin/SKILL_CAPABILITY_GUIDE.md` | Shipped with the Claude plugin package and checked against the renderer. |
| Claude_MCP | Reuses the Claude CLI/plugin instruction surface | Leader-driven worker runtime over `claude -p --resume`; runtime-only provider-neutral worker path, not a separate LLM/interview backend. |
| OpenCode | Global `AGENTS.md` in the active OpenCode config directory | Installed by OpenCode setup for plugin and subprocess modes. |
| Gemini | `~/.gemini/GEMINI.md` | Installed by Gemini setup as a managed section in the global Gemini memory file. |
| Kiro | `~/.kiro/steering/ouroboros-skill-capability-guide.md` | Installed by Kiro setup as a global steering file. |
| Copilot | `~/.copilot/ouroboros-instructions/AGENTS.md` | Installed by Copilot setup; both CLI and experimental [ACP](copilot-acp.md) transports inject that directory through `COPILOT_CUSTOM_INSTRUCTIONS_DIRS` and reuse existing skill interception. |
| GJC | `<agent-dir>/rules/ouroboros-skill-capability-guide.md` | Installed by GJC setup as a setup-owned, renderer-generated capability artifact. |
| Antigravity | No setup-owned capability artifact yet | Known gap: Antigravity (the `agy` binary, Google's Gemini CLI successor) can be selected as a runtime, but setup does not yet install a durable agy-owned instruction artifact. Use `render_backend_skill_capability_guide("antigravity")` when building Antigravity prompts until a stable artifact surface exists. |
| Vibe | On-demand local Desktop handoff | `ouroboros run vibe-desktop` renders the Seed. CLI execution uses the shared skill dispatcher. Setup does not install persistent instructions. |
| Grok | No setup-owned capability artifact yet | Known gap: Grok Build (the `grok` binary) can be selected as a runtime, but setup does not yet install a durable grok-owned instruction artifact. Use `render_backend_skill_capability_guide("grok")` when building Grok prompts until a stable artifact surface exists. |
| Goose | No setup-owned capability artifact yet | Known gap: setup can select Goose as a runtime, but no durable Goose instruction surface or Goose-specific `SkillExecutionCapability` entries are registered yet. Keep skill requirements runtime-neutral and rely on runtime-local operator guidance until a Goose artifact installer exists. |
| Pi | No setup-owned capability artifact yet | Known gap: Pi has generic rendered capability guidance in the registry, but setup does not yet install it into a durable Pi-owned instruction artifact. Use `render_backend_skill_capability_guide("pi")` when building Pi prompts until a stable artifact surface exists. |
| OMP | No setup-owned capability artifact yet | Known gap: OMP (Oh My Pi, the `omp` CLI) has generic rendered capability guidance in the registry, but setup does not yet install it into a durable OMP-owned instruction artifact. Use `render_backend_skill_capability_guide("omp")` when building OMP prompts until a stable artifact surface exists. |
| Zcode | No setup-owned capability artifact yet | Known gap: Zcode (Z.ai GLM-5 agent, the `zcode` CLI) can be selected as a runtime, but setup does not yet install a durable zcode-owned instruction artifact. Use `render_backend_skill_capability_guide("zcode")` when building Zcode prompts until a stable artifact surface exists. |
| Megacode | Managed `## Ouroboros` block in the harness `AGENTS.md` (`harness paths` → `CONFIG`) | Partial: `ouroboros setup --runtime megacode` writes `ooo` routing plus the capability-word mapping (`ask_user`, `run_shell`, `inspect_code` → harness tools) and copies the skills, but does not install the rendered guide. Use `render_backend_skill_capability_guide("megacode")` when a fuller guide is needed. |
| Host | No setup-owned capability artifact | Host-driven dispatch runtime (`OUROBOROS_AGENT_RUNTIME=host`): the calling MCP host model spawns the execution subagents itself, so the capability surface is the host's own instruction set plus the MCP server instructions; there is no spawned CLI to install an artifact for. |

## Seed generation client-gate enforcement

For requests using an interview `session_id`, successful and delegated
`ouroboros_generate_seed` responses include
`required_client_gates`, `accepted_client_gates`, and `missing_client_gates`
metadata. The accepted list
is derived from the caller's `client_gates` acknowledgements: it shows what the
caller reported, not proof that the Seed-ready Acceptance Guard ran or that a
person approved the Restate gate. The server does not independently validate
those actions or issue an audit receipt. By default, missing acknowledgements
remain warnings for compatibility with existing clients. Set
`OUROBOROS_REQUIRE_CLIENT_GATES=1` to reject requests with missing names; this
hard precondition still checks caller-supplied names, not evidence of the gates.

The interview-less `session_context` path checks structural completeness but
does not evaluate `client_gates` or include this metadata, even when
`OUROBOROS_REQUIRE_CLIENT_GATES=1`. Do not rely on that setting to enforce
client-gate acknowledgements on this path.

### Planning within the user's constraints

Suppose the user says, “Build a personal reading list. I need to see my saved
titles offline. No network calls or sharing. You choose the layout.”
The interviewer can compare compact rows with a shelf of locally drawn book
spines. Rows fit more titles on screen, while spines make the list easier to
browse visually. Fetching cover art online would break the network constraint.

If acceptance criterion 1 is “I can see my saved titles offline,” the server's
LLM can recommend compact rows and explain the trade-off in its
optional internal `DESIGN_PLAN` array. Each entry refers to an existing criterion
by number, starting at 1. The recommendation goes into `Seed.assumptions` as
non-binding guidance. Neither layout becomes a requirement without user approval.

This adds no interview turn, approval gate, or public Seed field. Deterministic
generation from `session_context` or confirmed references stays unchanged.

## Fallback behavior for new runtimes without generated artifacts

When adding a new runtime that does not yet have a durable instruction surface
owned by `ouroboros setup`, clients should render
`render_backend_skill_capability_guide(<backend>)` when building prompts or
user-facing setup guidance, but must not copy long adapter sections into
individual `SKILL.md` files.

The fallback for new runtimes should stay conservative:

1. Keep `SKILL.md` files runtime-neutral.
2. Keep backend-specific execution wording in `src/ouroboros/backends/capabilities.py`.
3. Add an installer only when the runtime has a stable, documented artifact
   surface that setup can refresh idempotently.
4. If no such surface exists, document the gap here and rely on the generic
   backend guide until the runtime integration grows one.

## Contributor checklist for capability changes

Use this checklist when a PR adds, removes, renames, or materially changes an
abstract capability used by any skill.

1. Update the relevant `SKILL.md` `required_capabilities` or instructions using
   runtime-neutral capability names.
2. Update `src/ouroboros/backends/capabilities.py` with the matching
   `SkillExecutionCapability` entries for every maintained backend.
3. Update any setup-owned or packaged instruction artifacts that are checked in,
   such as `.claude-plugin/SKILL_CAPABILITY_GUIDE.md`, when renderer output
   changes.
4. Update this document when a runtime's generated artifact surface changes or a
   backend has a known gap.
5. Add or update tests that prove the rendered guide and installed artifacts
   contain the capability.

Recommended targeted checks:

```bash
uv run pytest -q \
  tests/unit/backends/test_capabilities.py \
  tests/unit/test_runtime_skill_capability_docs.py \
  tests/unit/test_runtime_instruction_artifacts.py \
  tests/unit/test_claude_plugin_skill_guide.py \
  tests/unit/test_codex_artifacts.py::TestInstallCodexRules::test_packaged_rules_include_rendered_skill_capability_guide \
  tests/unit/hermes/test_artifacts.py
```

## Adding a new runtime artifact

When a runtime gains a stable rule/skill/plugin instruction surface:

1. Add or refine its `SkillExecutionCapability` entries in
   `backends.capabilities`.
2. Consume `render_backend_skill_capability_guide("<backend>")` from the
   runtime installer or package artifact.
3. Add an artifact test that proves setup/package output contains the rendered
   guide and does not duplicate generated sections on refresh.
4. Update the coverage table above.
