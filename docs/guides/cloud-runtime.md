# Cloud Sandbox / Zero-Daemon Runtime

The portable runtime keeps its durable workflow state in
`<workspace>/.ouroboros-cloud/state.json`. It does not use `HOME`, XDG state,
private GitHub credentials, background daemons, or runtime sockets.

Environment detection is available through `ouroboros.cloud.detect_environment`.
It recognizes `/workspace`, `CODEX_CLOUD`, unavailable HOME/XDG directories,
`GIT_TERMINAL_PROMPT=0`, and explicit daemon/socket restrictions. These facts
are diagnostic inputs; the portable driver always remains usable when they are
restricted.

The host-shell driver is deterministic: planned commands run in list order,
once each, from the workspace with `GIT_TERMINAL_PROMPT=0`. Typical use is:

```console
ooo cloud init --workspace . --seed "Build a report"
ooo cloud plan --workspace . 'python -m compileall -q src' 'uv run pytest tests/unit/cloud -q'
ooo cloud next --workspace .
ooo cloud record-evidence tests passed --workspace .
ooo cloud verify --workspace .
ooo cloud bundle-export portable.tar.gz --workspace .
ooo cloud bundle-import portable.tar.gz --workspace ./restored
```

Bundles contain only the JSON state and a bootstrap marker. Import validates
member names and rejects links, so it requires no network, authentication, or
nested runtime process.

## Live ChatGPT Work check (2026-11-30)

Aside used the configured account and profile, but the browser opened at
`https://chatgpt.com/auth/login?next=%2F`. Because the fresh-chat login was
unavailable, no ChatGPT Work cloud computer was reached and no `uname -a` or
cloud-runtime result was observed. No existing/private chat, account settings,
billing, or other service was opened or changed.

The local restricted-host simulation did complete the equivalent CLI roundtrip
with `env -i`, isolated HOME/XDG directories, `CODEX_CLOUD=1`, and
`GIT_TERMINAL_PROMPT=0`; it ended with `ISOLATED_CLOUD_ROUNDTRIP_OK`.
