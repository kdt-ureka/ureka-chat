# CN 배포 인계 — PR #12 리뷰 5번

추적: https://github.com/kdt-ureka/ureka-chat/issues/25

2026-11-10 확인한 ureka-gitops main에는 chat의 Application·DB·Secret 설정이 없습니다. 이 문서는 배포 완료를 뜻하지 않습니다. 실제 리소스 적용은 CN의 GitOps PR과 배포 검증으로 완료합니다.

| 구성 | 기준 |
|---|---|
| api Deployment | 동일 digest 이미지에서 `python -m uvicorn app.main:app --host 0.0.0.0 --port 8080`, Service·healthz/readyz probe |
| worker Deployment | 같은 digest 이미지에서 `python -m app.worker`, HTTP Service/probe를 api처럼 복사하지 않음. 프로세스 종료·재시작 및 backlog 알람 검증 |
| migration Job | `python -m alembic upgrade head` 완료 후 api·worker 롤아웃 |
| 공통 설정 | DATABASE_URL, AUTH_CONTRACT_MODE=jwt, JWT_ISSUER=ureka-auth, INTERNAL_SERVICE_TOKEN, AI_MODE=gemini, AI_MAX_ATTEMPTS=3, 모델별 AI_*_MODEL |
| API 전용 설정 | API_DOCS_ENABLED=false, JWT_PUBLIC_KEY_FILE=마운트된 공개키 경로 |
| ESO/Secret | DB 접속값, INTERNAL_SERVICE_TOKEN, AI_API_KEY는 Secret으로 주입. JWT는 공개키만 마운트. 키 원문·실제 ARN/계정 ID는 GitOps에 커밋 금지 |
| 외부 연결 | api와 worker 모두 Gemini API HTTPS 연결 필요(페르소나 생성은 api, 해석·답변은 worker). NetworkPolicy 자체는 DNS 이름을 일반적으로 지원하지 않으므로 CNI의 FQDN 정책 또는 승인된 egress proxy 방식으로 CN이 구체화 |
| 내부 연결 | 각 프로세스에 DB, 필요한 content/recommend HTTP 연결, DNS만 허용. 사용자 Ingress에 /internal/** 노출 금지 |
| 관측 | api /internal/v1/metrics를 내부 토큰으로 scrape. worker의 LLM 집계는 DB를 통해 api에서도 보임. 중복 replica scrape 총합 주의 |

## 완료 검증

- 합성 데이터로 auth JWT → api → worker → Gemini/recommend/content 흐름 확인
- api/worker 분리 재시작, PROCESSING lease 복구, backlog와 실패 관측 확인
- 문서 경로 404, 내부 메트릭 무토큰 401, 시크릿 로그/라벨 누출 없음 확인
- 동일 이미지 digest, Secret 전달, egress deny/allow 동작 확인
- 운영 키 회전과 공개키 배포 순서 별도 검증

배포 대상 namespace·SecretStore/remoteRef·이미지 digest·DB 운영 접속값은 CN 환경 설정으로 확정합니다. 임의의 값을 넣어 Application을 활성화하지 않습니다.
