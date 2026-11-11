# Provisional product picture — v1

Status: presented for review; no actual user response received in this execution.

User statements: the model should synthesize a minimum feasible product picture;
distinguish user statements, model assumptions and unresolved points; preserve
the exact version and explicit response; corrections, rejection and uncertainty
must not count as consent. Model/workflow selection remains open.

Model proposal: an opt-in interview turn shows a concrete output example, such
as `Category | Total / Food | 10 / Total | 10`, with the interview's own stated
requirements beside it. Separate fields show model assumptions, unresolved
decisions, feasibility evidence and why this is the minimum scope. The server
stores exactly the displayed content, its version/hash and transcript revision.
The user may approve that version, correct it, reject it, or remain unsure.
Corrections lead to a revised proposal requiring fresh approval. Missing or
stale approval blocks evidence readiness and Seed generation, even with a low
score or force. Existing sessions retain legacy behavior until explicit opt-in.

Model assumptions: a textual example is sufficient for this V1; generating a
graphical prototype and deploying a specialist judge are outside this proposal.
Approval is submitted as `approve vN` (or `승인 vN`) to avoid interpreting an
ambiguous yes or done as scope consent. This interaction choice is reviewable.

Feasibility basis: existing interview JSON persistence and MCP tool parameters
can carry versioned records; the current model can author the concrete example.
No new trained model is technically required. Automated verification exercises
these integrations, but does not establish human comprehension or product fit.

Minimum scope basis: one concrete example and one revision-bound response close
the missing scope-confirmation loop without requiring user research expertise.

Unresolved: actual user acceptance of this proposal and the preferred future
model/workflow remain open. Model selection is not required to test this path.
Approval confirms presented scope only, not feasibility, omitted requirements,
usability, or eventual product success.

User response evidence: **pending**. Automated fixture approvals are synthetic
test data and must never be described as this user's consent.


## Exact user review prompt submitted in this execution

검토용 V1 제안(v1)을 docs/research/provisional-v1-review.md에 저장했습니다. 인터뷰 모델이 구체적인 최소 결과 예시(화면·CLI 출력·문서 등), 사용자 발언, 모델 가정, 미결정 사항, 실현 가능성·최소 범위의 근거를 보여줍니다. 사용자는 그 버전을 승인·수정·거절하거나 모른다고 답할 수 있고, 수정 뒤에는 새 버전을 다시 확인합니다. 승인 내용·원문 응답·버전이 저장돼야 새 근거 기반 Seed 준비가 가능하며, 낮은 점수나 force로 우회하지 못합니다. 기존 세션은 명시적으로 전환하기 전까지 기존 흐름을 유지합니다. 모델/판정 방식의 최종 선택은 열어둡니다. 승인은 제시한 범위에 대한 확인이며 성공·완전성·사용성을 보장하지 않습니다. 이 V1 그림에 대한 의견은 무엇인가요?

Presented options: `v1 범위에 동의`, `수정이 필요함`, `이 제안은 거절`, `아직 판단하기 어려움`.
Freeform response was also available. No option was treated as selected.
Exact user response: **not received**. This must remain pending until an actual
user message arrives; elapsed time and test fixtures do not constitute consent.
