# Interview readiness: work provenance

## Git base and isolation

On 2026-11-12, `git ls-remote --symref origin HEAD refs/heads/main`
reported `origin` as `https://github.com/Q00/ouroboros.git`, default branch
`main`, at `592c667f076c3dad7ef68d7844e91480d80135d0`. The locally
recorded `origin/main` matched that remote result. The merge base of that
commit and this worktree's HEAD is the same commit.

The governed execution worktree is
`/home/lee3q/.ouroboros/worktrees/auto_51d353a9c140/ralph-c8e0e5eba08a6280b0f4049fe8840e`,
branch `ooo/ralph-c8e0e5eba08a6280b0f4049fe8840e`, HEAD
`2730afe3bea6a171f7de156dc5269fb08c889f10`. `git worktree list --porcelain`
confirms it is a distinct registered worktree from the referenced source
worktree. `git rev-list --left-right --count origin/main...HEAD` returned
`0 24`: this branch descends from the confirmed upstream commit, but is not
a clean branch directly at upstream. Its checkpoint includes pre-existing
README proposal commits and a `readiness-prototype` gitlink; `git diff --stat
origin/main...HEAD` showed `README.md` and that gitlink. These are not claimed
as part of the readiness implementation. No rebase, cleanup, or rewrite of
that prior history was performed.

## Preservation observations

The following are two read-only snapshots taken before and after the provenance
inspection within this dispatched task. They are not a reconstruction of the
state before the overall Ouroboros execution began. SHA-256 values hash the
exact output of the indicated command; identical values establish equality of
those outputs between these snapshots, not preservation at every earlier or
later time. Each command was run in the respective directory:

```
git status --porcelain=v1 --untracked-files=all | sha256sum
git diff --binary | sha256sum
```

| Worktree | Status before and after | Unstaged tracked diff before and after |
| --- | --- | --- |
| Referenced product source (exact path below) | `197e3c9eb0f802eab9f0767e34923a85e83e7ed9c5124fd3aae0068feb9fcd28` | `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| Prototype child of that source | `322163228a0d9bd4117e10767fe9cfe4a1c57df82c9a3401cd284ebbe6b1a215` | `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| `/home/lee3q/work/repos/lee3Q/ouroboros-docs` | `981f9b752f8d9f17075c6e5df10ae9fee402bd7af29b7763b87ae8d89e29c6a4` | `c9f2c264a1f51cf3e97773bc473324e1fff7365a575adc24a91bf720043fa482` |

The exact referenced product source path is
`/home/lee3q/.ouroboros/worktrees/ouroboros-readme-proposal-20261105/auto_51d353a9c140`.
It remained on `ooo/auto_51d353a9c140` at the same checkpoint and reported
` ? readiness-prototype` both times. Its child remained on
`codex/interview-readiness-prototype-20261112` at the upstream commit, with
five untracked files: `STATE.md`, `STATUS.md`,
`docs/research/interview-readiness-proposal.md`,
`src/ouroboros/bigbang/readiness.py`, and
`tests/unit/bigbang/test_readiness_experiment.py`. In that child, the command
`git ls-files --others --exclude-standard -z | sort -z | xargs -0 -r sha256sum | sha256sum`
returned `982813670efcf4e6e7adbc4089f93cd5a48b91eed8709e837dc8e09dc50eac45`
in both snapshots, checking untracked file contents as well as names. The docs
worktree remained on `codex/docs-comprehensive-20261104` at
`27fdd183ec468df71cb5790b3a473eaa68e04969` with existing tracked and many
untracked changes; its status digest covers names and statuses, not the
contents of untracked files. This inspection did not modify either referenced
worktree. Snapshot evidence cannot exclude changes made and undone between
observations, nor establish what happened before the first observation.

## Reproduction and remaining work

Run the remote check and the following from the isolated worktree:

```
git ls-remote --symref origin HEAD refs/heads/main
git rev-parse HEAD refs/remotes/origin/main
git merge-base HEAD refs/remotes/origin/main
git rev-list --left-right --count refs/remotes/origin/main...HEAD
git diff --stat refs/remotes/origin/main...HEAD
git worktree list --porcelain
git status -sb
```

These results are time-sensitive; later remote commits or local changes can
legitimately change them. The isolated worktree's `STATUS.md` and `STATE.md`
track current work and blockers. Other acceptance criteria, integration, and
final evaluation remain the responsibility of the parent execution. Nothing
in this record establishes a push, merge, deployment, or human validation.
