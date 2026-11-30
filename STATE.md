# Completion-pass hardening state

- Goal: fix the requested completion-pass issues #3111, #3093, and #3104, verify all gates, push the named branch, and open one Draft PR.
- Constraints: never merge, PR body must use `Refs #3111`, `Refs #3093`, and `Refs #3104`, no `Closes #` or `Fixes #`.
- Confirmed: branch is `fix/completion-pass-play-hardening-20261130` at `179cf49`, based on `origin/main`.
- Confirmed: #3111 and #3093 have prior merged fixes in `main`. #3104 remains open.
- Confirmed: current frame classification already measures empty-page FPS and current play planning already mentions Enter, but tests and wording need stronger contracts.
- Confirmed: current recheck prompt now names inverted show/hide and enable/disable predicates, CSS masking, and a bounded worker diff summary.
- Confirmed: focused completion-pass/playtest tests pass with 121 passed and 11 skipped. Ruff format/check, MyPy, module-size, and trust-boundary gates pass.
- Full pytest: the environment-synchronized run collected 39,076 tests but reported unrelated MCP/process/checkpoint failures under concurrent worktree load. The final fast gates for this change pass.
- Next: commit the final diff, push, and open one Draft PR.
