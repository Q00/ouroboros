# Fuzz lab state

- 목표: Q00/ouroboros PR #3129/#3130의 라이브 CI와 cloud runtime adversarial behavior를 독립 검증하고 Round 3 crash/disconnect/restart findings를 수정·기록한다.
- 금지선: 모든 편집·테스트·git 작업은 fuzz-lab worktree에서 수행; PR merge 금지; 비밀값 저장 금지; 기존 PR head force-push 금지.
- 확인된 사실: `origin/main`은 `35ce8911`로 fetch됐고 fuzz-lab HEAD와 공통 merge-base가 없다. 기존 PR #3129 head는 `58797a93`이다.
- 확인된 사실: Round 2 baseline은 `1d71e308`과 44 passed였다. Round 3 수정 후 cloud adversarial+upstream suite는 49 passed다.
- 확인된 사실: subprocess 실행 전 durable `active_step` marker와 POSIX directory fsync를 추가했다. restart는 불확실한 step을 기본 거부하며 `retry_interrupted=True`만 재시도를 허용한다.
- 확인된 사실: import가 destination workspace lock을 validation부터 rollback까지 공유하도록 수정했다. malformed version, blank plan, mismatched active marker는 fail closed한다.
- 확인된 사실: 384회 verify는 1.736초, receipts 128개, state 34,495 bytes, tracemalloc peak 290,783 bytes였다.
- 확인된 사실: `CI_AND_FUZZ_REPORT.md`와 dated Round 3 evidence, required live-feedback log가 존재한다. 결정론적 acceptance gate, py_compile, scoped Ruff, duplicate snapshot comparison, diff check가 통과했다.
- 확인된 사실: PR #3129는 Draft이며 최신 Python 3.12, Windows sandbox, Claude SDK가 통과했다. 이전 Windows failure는 run `46311664418`의 sandbox probe timeout이다. PR #3130은 Draft이며 fresh Python 3.12·Windows가 pending이고 나머지 listed checks는 통과했다.
- 확인된 사실: fuzz artifacts만 production `main` 위에 올린 `feat/ouroboros-fuzz-lab-r3-20261130`을 commit `9141668d`로 push했고 Draft PR #3133을 만들었다. README와 production source deletion, generated pyc는 publish commit에 없다.
- 확인된 사실: Draft PR #3133의 첫 Issue link check는 no-issue exemption label 부재로 실패했다. 저장소의 `no-issue` label을 적용해 check 재실행을 시작했다.
- 다음 행동: local gate와 Draft PR #3133 check 상태를 최종 확인한다.
