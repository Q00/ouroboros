# Fuzz lab state

- 목표: Q00/ouroboros PR #3129/#3130의 live CI와 captured cloud/runtime snapshot을 Round 6 real-runtime user journey와 failure recovery까지 독립 검증한다.
- 금지선: 모든 편집·테스트·git 작업은 fuzz-lab worktree에서 수행; PR merge 금지; 비밀값 저장 금지; 기존 PR head force-push 금지.
- 확인된 사실: `origin/main`은 `35ce8911`이며 이 branch는 fuzz-lab artifact와 검증 코드만 추가한다.
- 확인된 사실: Round 6 시작 전 fuzz suite는 61 passed, scoped Ruff와 compileall이 통과했다. Draft PR #3133의 당시 listed checks는 통과했다.
- 확인된 사실: export가 importer의 2 MiB member limit을 넘는 Git patch를 만들 수 있었고, persisted evidence가 plan 밖 step을 허용했으며, malformed sandbox probe가 `AttributeError`를 낼 수 있었고, cloud step이 `/bin/sh`에 고정돼 있었다.
- 변경한 사실: 두 cloud snapshot은 oversized generated member와 out-of-plan persisted evidence를 reject한다. 두 runtime snapshot은 malformed probe를 unavailable로 fail closed한다. cloud driver는 Windows `COMSPEC`를 선택한다.
- 확인된 사실: Round 6 journey는 실패한 `false` step, replan recovery, evidence, export/import, destination verify를 통과했다. live macOS `sandbox_exec` child는 root 안 쓰기를 허용하고 외부 쓰기를 `PermissionError`로 거부했다.
- 확인된 사실: targeted Round 6 suite는 6 passed, complete fuzz suite는 67 passed다. scoped Ruff format/check, compileall, diff check가 통과했다.
- 확인된 사실: Round 8 baseline plain `uv run pytest fuzz_tests -q` failed at collection because snapshot imports were not configured; the documented `PYTHONPATH` invocation passed 74 tests.
- 확인된 사실: detached descendants retaining inherited pipes stretched an 80ms timeout to about 3 seconds; streaming tar parsing also lacked an early member-count ceiling.
- 변경: both cloud snapshot copies now use daemon capture threads with one shared capture deadline and stream tar headers with a four-member cap; fuzz_tests has a snapshot import bootstrap and Round 8 parity/regression tests.
- 검증: Round 8 focused tests 8 passed; complete fuzz suite 82 passed in 6.97s; performance marker 1 passed; Ruff, MyPy, compileall passed. Broad repository pytest was stopped at 13% after baseline MCP detached-worker failures (probe did not exit within 15s; cleanup saw uninitialized EventStore); no final repository-wide summary exists.
- 확인된 사실: dated audit는 `docs/verification/2026-11-30-evolve-r6-real-runtime-e2e-simulation.md`에 기록했고 aggregate report를 갱신했다.
- 다음 행동: 전체 repository verification gate를 실행하고, 결과를 기록한 뒤 commit, push, deterministic acceptance gate, Draft PR check를 다시 검증한다.
