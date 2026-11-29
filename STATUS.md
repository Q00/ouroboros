# Ouroboros CI & Fuzz Lab

## 🗺️ 단계 / 로드맵
- [x] 1단계: 저장소·실행 경로·라이브 PR 체크 확인
- [x] 2단계: CloudDriver/VM runtime 범위의 snapshot과 adversarial fuzz audit 수행
- [x] 3단계: CI failure 원인과 actionable Task 2 피드백 정리
- [x] 4단계: 산출물·결정론적 게이트 검증
- [x] 5단계: Round 1 보안·경계 수정 및 독립 재검증
- [x] 6단계: Round 2 empirical concurrency, memory growth, output pressure, and export-race audit
- [x] 7단계: Round 3 crash/disconnect/restart idempotency and import-race audit
- [ ] 👉 8단계: 안전한 원격 반영 (현재 위치)

## 🛑 블로커
- 블로커: [환경 제약: fuzz-lab history가 `origin/main` 및 기존 PR head와 공통 merge-base가 없어 기존 PR 브랜치로 fast-forward할 수 없음]

## 🤖 AI 실행 맥락
- 마지막 커밋: `122be083` Round 3 crash recovery hardening in the fuzz-lab source branch
- 지금 손댄 파일: `snapshot/ouroboros/cloud/`, `snapshot/cloud-v1/`, `fuzz_tests/test_cloud_runtime_adversarial.py`, `CI_AND_FUZZ_REPORT.md`, `docs/verification/`, `STATE.md`, `STATUS.md`
- 다음 할 일: production `main` 위에 fuzz artifacts만 올린 draft 보관 branch를 commit하고 push한다.
