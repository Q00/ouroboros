# Q00/ouroboros — Grok Bot host integration

## 단계 / 로드맵

- [x] 1단계: 실제 Ouroboros 호스트·런타임 계약과 공식 Grok Bot 공개면 조사
- [x] 2단계: 명시적 호출 전용의 재사용 가능한 호스트 어댑터와 fake host 구현
- [x] 3단계: Seed 실행·평가·검증·복구 결과를 반환하는 MCP/도구 계약과 회귀 테스트 연결
- [ ] 👉 4단계: 최종 독립 검수와 커밋 완료 (현재 위치)

## 블로커

- 블로커: 없음
- 외부 미검증 조건: 공개 공식 자료에서 사용자 Grok Bot에 요청을 제출하고 응답을 받는 안정적인 외부 호스트 callback/API는 아직 확인하지 못함
- 기존 suite 환경 이슈: 선택적 MCP 의존성은 `--group mcp-test`로 보완했으며, 나머지 8개 기존 영역 실패는 변경 범위 밖에서 단독 재현됨

## AI 실행 맥락

- 마지막 커밋: 35ce8911 (origin/main 기준, 아직 미커밋)
- 지금 손댄 파일: `src/ouroboros/integrations/`, 호스트 통합 테스트·가이드·검증 로그
- 다음 할 일: 최종 diff 검수, 커밋, 커밋 SHA와 검증 명령 보고
