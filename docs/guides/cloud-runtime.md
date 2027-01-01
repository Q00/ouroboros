# Cloud Sandbox / Zero-Daemon Runtime

The portable runtime keeps its durable workflow state in
`<workspace>/.ouroboros-cloud/state.json`. It does not use `HOME`, XDG state,
private GitHub credentials, background daemons, or runtime sockets.

Environment detection is available through `ouroboros.cloud.detect_environment`.
It recognizes workspaces mounted below `/workspace`, `CODEX_CLOUD`, unavailable HOME/XDG directories,
`GIT_TERMINAL_PROMPT=0`, and explicit daemon/socket restrictions. It evaluates
`XDG_CONFIG_HOME` and `XDG_DATA_HOME` independently, including their HOME-based
defaults. These facts are diagnostic inputs; the portable driver always remains
usable when they are restricted.

The host-shell driver is deterministic: planned commands run in list order,
once each, from the workspace with `GIT_TERMINAL_PROMPT=0`.

From an Ouroboros checkout with the test dependencies installed, run one
`cloud next` per planned step. Inspect the JSON `returncode` after each turn.
Only record `passed` if that command succeeded. The CLI can report a failed
command and still exit successfully.

```console
ooo cloud init --workspace . --seed "Build a report"
ooo cloud plan --workspace . 'python -m compileall -q src' 'python -m pytest tests/unit/cloud -q'
ooo cloud next --workspace .
ooo cloud record-evidence compilation passed --workspace . --step 0
ooo cloud next --workspace .
ooo cloud record-evidence tests passed --workspace . --step 1
ooo cloud verify --workspace .
```

If a turn disconnects, inspect `ooo cloud status --workspace .` and the
command's effects before acknowledging an in-flight step. For example, use
`ooo cloud recover 0 --workspace . --step 0` only if step 0 was interrupted
and you confirmed it succeeded. Skip recovery after a normal return.

Verification is fail-closed. A valid run has at least one planned step, one
persisted checkpoint, successful return codes, and non-whitespace evidence
covering every planned step. Explicit evidence may target only a completed
step, so a future step cannot be marked observed before its host turn runs.
The most recent 64 verification receipts are retained so repeated host-turn
checks cannot grow the state file without bound. Cloud state mutations and
bundle transfers use a workspace-local file lock, so concurrent host turns
consume each planned step exactly once and an export observes one consistent
state-and-patch snapshot.
Before executing a command, the driver persists an `in_flight` intent. A
disconnect after the command's side effect therefore blocks automatic replay;
the next host turn must inspect the effect and use `cloud recover` to record the
observed result. This gives host turns an explicit at-most-once restart boundary
without pretending that a killed process can know whether its child finished.
Replanning is rejected while that intent exists, so a new plan cannot erase an
unacknowledged side effect.

To transfer a verified workspace, prepare a separate checkout at the recorded
base revision and review the imported plan before approving it.

```console
ooo cloud bundle-export portable.tar.gz --workspace .
ooo cloud bundle-import portable.tar.gz --workspace ../restored
ooo cloud approve --workspace ../restored
```

Bundles contain the JSON state, the generated bootstrap script, and (when the
workspace is a Git checkout) a binary-safe `execution.patch` relative to the
revision recorded when the run was initialized. The patch includes safe,
non-ignored regular files created during the cloud run. A sorted SHA-256
manifest covers every payload, and tar/gzip metadata is normalized so repeated
exports are byte-for-byte identical. Import validates every member, checksum,
and the exact generated bootstrap payload before writing; a corrupted
checkpoint cannot replace a good one. The manifest is a checksum rather than
a cryptographic signature, so imported plans are marked unapproved and
require `cloud approve` before execution.

When a patch is present, import first checks that local `HEAD` still equals the
cloud base revision and runs `git apply --check`. If local `main` advanced or
the patch no longer applies, import fails with a conflict and does not apply
the patch. The state-only legacy bundle form remains readable, but an
execution patch always requires the manifest.
Import also restores the prior patch, checkpoint, and bootstrap targets if a
later target write fails after patch application. State files are capped at
2 MiB and reject non-standard JSON numbers before persistence.

## Live ChatGPT Work check (2026-11-30)

Aside used the configured account and profile and opened a brand-new temporary
ChatGPT Work chat. The cloud host returned:

```text
Linux 3a7e687d67fe 6.18.57 #1 SMP Tue Oct 20 21:56:04 UTC 2026 x86_64 GNU/Linux
{"roundtrip":true}
```

No existing/private chat, account settings, billing, or other service was
opened or changed.

The local restricted-host simulation did complete the equivalent CLI roundtrip
with `env -i`, isolated HOME/XDG directories, `CODEX_CLOUD=1`, and
`GIT_TERMINAL_PROMPT=0`; it ended with `ISOLATED_CLOUD_ROUNDTRIP_OK`.
