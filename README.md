# ureka-chat

[ureka-docs](https://github.com/kdt-ureka/ureka-docs)가 요구사항·API·DB·협업 규칙의 기준입니다. 이 저장소는 Python 3.12 / FastAPI 기반 chat 서비스이며 PostgreSQL 18, SQLAlchemy async + psycopg, Alembic을 사용합니다.

## 로컬 실행

Docker Desktop 실행 후 다음 명령을 저장소에서 실행합니다.

```sh
docker compose build test
docker compose up -d api worker
docker compose run --rm fixture-token python -m tests.smoke_local
curl -fsS http://127.0.0.1:8082/readyz
```

호스트 포트는 127.0.0.1:8082입니다. API, 별도 worker, 모의 추천/content HTTP 서버, PostgreSQL을 실행합니다. migration과 합성 시스템 페르소나 seed는 전용 시작 컨테이너가 적용합니다. 실제 외부 AI나 사용자 데이터는 사용하지 않습니다. API·worker에는 테스트 공개키만 제공하고 테스트 개인키는 별도 fixture 도구 볼륨에 둡니다.

스모크 명령은 매번 별도 합성 이용자를 만들어 실제 HTTP로 인증·페르소나·SSE·상태 복구·장르 추천을 검사하고 종료 시 그 이용자를 정리합니다. 수동 Swagger 계정의 한도를 소모하지 않으며 토큰을 출력하지 않습니다. 로컬 개발용 회원 JWT가 필요하면 다음 명령으로 발급할 수 있습니다. 이 토큰과 키는 로컬 합성 데이터 전용입니다.

```sh
docker compose run --rm fixture-token python -m tests.local_fixtures token
```

Swagger는 http://127.0.0.1:8082/docs 를 새로고침한 뒤 **Authorize** 버튼을 누릅니다. Value에는 `Bearer ` 접두어 없이 JWT 문자열만 붙여 넣고 Authorize → Close를 누르세요. Swagger가 Authorization 헤더에 Bearer를 붙여 전달합니다. 토큰 수명은 15분이므로 만료되면 다시 발급합니다.

예를 들어 위 토큰을 `LOCAL_TOKEN`에 넣은 뒤 목록을 조회합니다.

```sh
curl -fsS http://127.0.0.1:8082/api/chat/v1/personas -H "Authorization: Bearer $LOCAL_TOKEN"
```

로컬 카탈로그의 장르 UUID는 `00000000-0000-7000-8000-000000000001`~`003`입니다. 운영 seed가 아니며 운영 ID로 복사하지 않습니다.

PostgreSQL은 tmpfs를 사용합니다. 컨테이너를 삭제·재생성하면 로컬 데이터가 사라집니다. 테스트 DB `ureka_chat_test`와 수동 실행용 `ureka_chat_local_test`를 분리하여 회귀 테스트가 수동 실행 데이터를 지우지 않게 했습니다. 테스트·migration 명령에 운영 DB URL을 넣지 않습니다. 기존 다른 Compose 프로젝트와 볼륨은 사용하지 않습니다.

```sh
docker compose down
```

이 명령은 이 프로젝트 컨테이너를 종료합니다. 키 볼륨은 유지됩니다. 초기화가 필요할 때만 로컬 데이터 폐기를 확인하고 별도로 처리합니다.

## 검증

```sh
docker compose build test
docker compose run --rm test python -m pytest -q
docker compose run --rm test python -m ruff check .
docker compose run --rm test python -m ruff format --check .
docker compose run --rm test python -m pip check
docker build -t ureka-chat:local .
```

통합 테스트는 실제 PostgreSQL을 사용하며 `TEST_DATABASE_URL`이 없는 이미지 빌드에서는 명시적으로 skip합니다. CI의 테스트 job은 PostgreSQL 18을 제공하므로 통합 테스트도 실행합니다. `TEST_DATABASE_URL`은 이름이 `ureka_chat_test`인 전용 DB만 허용하며, 통합 테스트는 그 DB의 chat 스키마와 migration 버전을 초기화한 뒤 새로 검증합니다. API 테스트는 HTTPX 모의 transport, 실행 스모크는 실제 모의 HTTP 서버를 사용합니다.

Ruff 기준은 110자 formatter와 E4/E7/E9/F/I입니다. 신규 함수의 타입 힌트를 작성하고 AST 회귀 검사로 누락을 확인합니다. 타입 검사와 coverage 도구/임계값은 현재 구성되어 있지 않습니다. 테스트 통과는 실제 인증 서비스·추천 서비스 연동이나 운영 성능 달성을 뜻하지 않습니다.

## 구현 범위

- API-CHAT-004·005: 시스템/본인 커스텀 목록, 회원당 하나 생성, 유효 장르 최소 3개.
- API-CHAT-006: 이름 단독·취향 단독·동시 수정과 기존 대화 유지. 이름은 NFC/trim 후 1~20자이며 줄바꿈을 허용하지 않습니다.
- API-CHAT-008·010: 시스템 장르 추천, 별도 한도, 직전 다음 한 번 제외, 검증된 시청처 링크와 멱등 시청 기록.
- API-CHAT-011~013: 소유자 대화 목록·대화·메시지 페이지 조회.
- API-CHAT-014~016: 회원 커스텀 채팅 SSE, 상태 복구, 한도 조회. 시스템 자유 채팅은 후속 Should.
- 내부 subject-cleanups: 탈퇴/비회원 만료 삭제, 중복 처리, 늦은 작업 차단. 차단 기록은 안전한 제거 조건이 확정되기 전 삭제하지 않습니다.
- 접수와 차감은 원자적이며 접수 후 실패해도 차감합니다. PostgreSQL worker lease와 전체 15초 기한을 사용하며 HTTP 연결 종료가 작업을 취소하지 않습니다.
- `/healthz`는 생존, `/readyz`는 DB 연결, `/internal/v1/metrics`는 내부 토큰으로 보호한 로컬 지표입니다. 원문·토큰·actor ID를 지표에 넣지 않습니다.

이번 범위에서 제외한 API/입력은 OpenAPI에 새 기능으로 노출하지 않습니다. 프론트엔드, 실제 recommend RAG 검색 연동과 content DB 직접 접근, 마이페이지·관심 없음·사용자 대화 삭제·일반 시스템 채팅·배포·성능 합격 기준은 포함하지 않습니다. 선택 조건은 계약대로 보존/전달하지만 실제 검색 함수의 러닝타임 적용은 제공자 계약 변경과 실제 연동 검증이 필요합니다. 성인 여부로 추가 노출 필터를 적용하지 않습니다.

## 응답·후속 요청 계약

추천 item은 `{content, reason, watchProviders, externalRating}`의 중첩 구조입니다. 평점이 없으면 null을 유지합니다. 공개 시간은 +09:00으로 보내고 DB는 UTC로 유지합니다. 기존 로컬 snapshot의 평탄한 카드는 조회 adapter에서 새 형식으로 변환하므로 기존 대화를 삭제할 필요가 없습니다.

동일 actor/persona의 후속 요청은 마지막 완료 입력의 조건을 유지하고, 명시한 빈 배열은 해당 선택을 해제합니다. finalOverrides가 conditions보다 우선합니다. 직전 비어 있지 않은 성공 추천을 다음 추천에서 제외하고, 실패·0편은 그 기준을 덮어쓰지 않습니다. 추천 답변의 항목 누락·중복·알 수 없는 ID·공백 사유는 답변 AI 호출의 재시도에 포함합니다. HTTP/형식 오류와 같은 시도 예산(기본 3회, 설정상 최대 4회, 최초 호출 포함)을 공유하고 성공 시 즉시 종료합니다. 해석·검색은 이 재시도로 다시 실행하지 않으며 전체 15초 기한은 유지합니다. 0건 검색은 빈 추천 배열과 안내 답변으로 정상 처리합니다. 일반 대화(CHAT)에서 AI가 추천 필드를 생략하거나 빈 추천 배열을 반환하면 추천 없음으로 간주해 `null`로 정규화하며, 실제 추천 항목이 포함된 배열은 계속 거절합니다.

완료된 멱등 키는 현재 카탈로그 장애와 무관하게 저장 결과를 재사용하되 인증·소유권·탈퇴 차단은 다시 확인합니다.

만료 JWT는 AUTH_TOKEN_EXPIRED, 누락은 AUTH_UNAUTHORIZED로 구분합니다. 오류·상태 코드와 공개 DTO를 OpenAPI에 등록하고, X-Request-Id는 HTTP 응답·내부 호출·worker에서 동일하게 사용합니다.

## 인증과 환경 변수

`AUTH_CONTRACT_MODE=jwt`(기본값)는 auth 계약의 RS256 JWT를 검증합니다. `JWT_PUBLIC_KEY` 또는 `JWT_PUBLIC_KEY_FILE`로 공개키를 설정해야 하며 미설정은 503, 유효하지 않은 토큰은 401입니다. `local-fixture`는 합성 토큰 검증용 동일 형식이며 `disabled`는 명시적으로 인증을 중단합니다. issuer는 `ureka-auth`, 회원은 `sub=user_id`, `actor_id`, `typ=access`, `fid`, `iat`, `exp`를 요구합니다. 회원·guest 모두 `actor_id`가 필수이며 누락 시 401 `AUTH_UNAUTHORIZED`입니다. guest는 `sub=actor_id`, `typ=guest`이고 `fid`가 없어야 합니다. `roles`는 auth가 회원 토큰에 발급하며 chat은 권한 판단에 사용하지 않습니다. aud는 검사하지 않습니다. auth 이외 서비스에서는 복사된 access 토큰이 만료까지 통과할 수 있습니다. 실제 auth 통합 실행 및 운영 키 회전은 배포 전에 별도로 검증해야 합니다.

| 변수 | 용도 |
|---|---|
| DATABASE_URL | PostgreSQL SQLAlchemy URL (`postgresql+psycopg://...`) |
| TEST_DATABASE_URL | 명시적 테스트 DB URL, 회귀 테스트 데이터 초기화 대상 |
| AUTH_CONTRACT_MODE | 기본 jwt, 로컬 합성 테스트는 local-fixture, 명시적 중단은 disabled |
| API_DOCS_ENABLED | 기본 false. 로컬 Swagger 사용 시 true |
| JWT_PUBLIC_KEY / JWT_PUBLIC_KEY_FILE | auth RS256 공개키 PEM 또는 파일 |
| JWT_ISSUER | 기본 ureka-auth (JWT_AUDIENCE는 사용하지 않음) |
| INTERNAL_SERVICE_TOKEN | 내부 송수신 토큰, 미설정 상태에서는 내부 호출 거부 |
| RECOMMEND_BASE_URL / CONTENT_BASE_URL | 외부 서비스 주소, 로컬에서는 모의 provider |

`.env`는 저장소 루트 파일만 읽으며 이미지에는 넣지 않습니다. 실제 secret은 커밋하지 않습니다. migration은 서버가 자동 실행하지 않으며 운영 DB에 문서 DDL을 직접 실행하지 않습니다.

```sh
python -m alembic upgrade head
python -m app.worker
```

직접 실행하려면 Python 3.12 가상 환경에 해시 고정 의존성을 설치하고 위 환경 변수를 제공해야 합니다. 기본 권장 환경은 Docker입니다.

## 의존성 고정과 배포 경계

`pyproject.toml`이 선언 기준이고 requirements 두 파일은 기존 `Dockerfile.tools`와 `scripts/lock-dependencies.sh`로 Linux/Python 3.12에서 생성합니다. 해시는 손으로 수정하지 않습니다. runtime 이미지는 비root로 실행하며 테스트 도구·fixture·개인키를 포함하지 않습니다.

코드 변경은 이슈·작업 브랜치·PR과 승인 절차를 거칩니다. main 병합은 prod 배포가 아닙니다. 실제 auth/content/recommend 연동 검증, 운영 seed, 러닝타임 검색 계약, GitOps·모니터링 대시보드/알람 연결은 후속 인계 대상으로 남아 있습니다.


## chat AI 오케스트레이션 (docs PR #18 기준)

설계 변경: [ureka-docs PR #18](https://github.com/kdt-ureka/ureka-docs/pull/18). docs 승인과 별개로 사용자 지시에 따라 병행 구현했으며, recommend 저장소는 변경하지 않았습니다.

- 일반 대화: chat 해석AI → chat 답변AI. recommend를 호출하지 않습니다.
- 추천 대화: chat 해석AI → recommend 검색 후보 → content 상세 → chat 답변AI.
- 장르 추천: 의도가 명시돼 해석AI를 생략합니다. 페르소나 생성도 chat AI가 담당합니다.

해석 요청은 [Gemini 구조화 응답](https://ai.google.dev/gemini-api/docs/structured-output)의 `responseJsonSchema`로 조건 자료형을 지정합니다. `excludeWatched`는 boolean이며 배열·문자열·null을 허용하지 않습니다. 서버의 엄격한 검증도 유지합니다. 실패하면 허용된 필드명·오류 종류·기대/실제 자료형만 다음 시도에 전달합니다. HTTP/형식/검증 오류는 같은 시도 예산과 전체 15초 기한을 공유합니다.

API와 worker는 `app.ai` 로거에 JSON `ai_attempt` 기록을 남깁니다. `requestId`는 HTTP 추적 번호, `chatRequestId`는 채팅 접수 번호이며 두 번호로 해석·답변의 시도와 최종 상태를 연결할 수 있습니다. 페르소나 생성 등 채팅 접수 전 AI 호출의 `chatRequestId`는 null입니다. 단계·모델·프롬프트 버전·시도·HTTP 상태·결과와 검증 오류 라벨만 기록하고, 질문/답변 원문·실제 잘못된 값·토큰·actor ID·알 수 없는 추가 필드명은 출력하지 않습니다. 검증 오류는 최대 8개이며 허용되지 않은 필드명은 `unknown_field`로 대체합니다. 이 기록은 도입 후 요청의 추적용으로, 기존 실패의 원인을 소급 복원하지는 못합니다.
- recommend는 `recommend-search-v2` 계약의 candidates/evidence/metadata를 반환해야 합니다. 구 replyText/responseType 응답은 거절합니다. 실제 recommend가 새 계약을 지원하기 전까지 실제 검색 통합은 완료되지 않은 상태입니다.
- 후보 밖의 ID·중복·빈 답변을 거절하며 링크·상세는 content에서 조회한 값만 사용합니다. 완성 답변을 검증·저장한 뒤 SSE로 보내며 토큰 스트리밍을 구현한 것으로 표시하지 않습니다.
- 접수 후 전체15초 안에서 처리합니다. 외부 AI 실패만 기본 최대3회 시도하며 AI_MAX_ATTEMPTS를 명시적으로4로 설정하면 최대4회입니다. 최초 시도를 포함하고 성공 즉시 종료합니다. DB·recommend HTTP 전체를 이 횟수로 재시도하지 않습니다. SDK 없이 HTTPX를 사용해 숨은 SDK 재시도를 피합니다.

기본 Compose는 **해석·답변·페르소나 AI와 recommend 검색 모두 모의 서버**를 사용합니다. 실제 AI 키나 외부 유료 호출 없이 테스트할 수 있습니다. `안녕`은 일반 대화 모의 경로이며 그 밖의 문장은 추천 모의 경로입니다.

실제 chat AI를 사용하려면 저장소 `.env` 또는 환경에 AI_API_KEY를 넣고 명시적으로 다음 override를 적용합니다. 키를 커밋하거나 프론트에 전달하지 않습니다.

```sh
docker compose -f compose.yaml -f compose.ai.yaml up -d api worker
```

이때 **chat의 Gemini 호출만 실제로 전환**됩니다. 검색 후보는 여전히 모의 recommend입니다. 실제 검색까지 연결하려면 후속 recommend 구현과 주소 설정이 필요합니다. 실제 키를 제공받지 않아 유료 AI 호출·모델 접근 권한·실제 출력 품질은 검증하지 않았습니다.

| 설정 | 기본/의미 |
|---|---|
| AI_MODE | 일반 실행 disabled, 기본 Compose local-fixture, 실제 override gemini |
| AI_API_KEY | 기본 없음, SecretStr로 처리. 실제 키는 환경/secret 주입 |
| AI_BASE_URL | 실제 Gemini 공식 호스트. local-fixture에서만 모의 서버 주소 허용 |
| AI_INTERPRET_MODEL / AI_ANSWER_MODEL / AI_PERSONA_MODEL | 문서 기준 gemini-3.1-flash-lite, 각각 변경 가능 |
| AI_MAX_ATTEMPTS | 기본3, 최초 포함1~4 |

프롬프트는 app/prompts의 버전 파일로 관리합니다. 실행 모델·프롬프트·시도 횟수와 검색 버전을 저장하고 입력 snapshot은 사후 수정하지 않습니다. 외부 REST 형식은 [Gemini generateContent 공식 명세](https://ai.google.dev/api/generate-content?hl=en)를 기준으로 합니다.

내부 인증 환경변수는 `INTERNAL_SERVICE_TOKEN`을 사용합니다. 기존 `INTERNAL_TOKEN`은 전환 기간에만 대체값으로 허용하며 사용 시 값 없이 폐기 예정 경고를 기록합니다. 두 변수가 함께 있으면 새 변수가 우선하며, 새 변수가 빈 값이어도 이전 값으로 대체하지 않습니다. HTTP 헤더 `X-Internal-Token`은 유지합니다.


## PR #12 관측·배포 인계

- API 문서(`/docs`, `/redoc`, `/openapi.json`, Swagger OAuth redirect)는 `API_DOCS_ENABLED=false`가 기본이며 404로 응답합니다. 로컬 Compose만 true로 켭니다. 변경한 환경변수는 프로세스 재시작 후 반영합니다.
- 외부 Gemini 호출에는 내부 `X-Request-Id`를 보내지 않습니다. 내부 서비스 호출의 추적 헤더는 유지합니다.
- Alembic `0002_llm_metrics`를 api·worker 시작 전에 적용합니다. 추가 테이블은 개인정보가 없는 운영용 집계이며 업무 ERD 테이블을 변경하지 않습니다.
- `ohp_llm_calls_total{stage,outcome}`: 논리 AI 호출 수. `ohp_llm_attempts_total{stage,outcome}`: 실제 HTTP 시도 수(재시도 포함). stage는 interpret/answer/persona, outcome은 success/failure입니다.
- `ohp_llm_tokens_total{stage,outcome,type}`: 제공자가 응답에 알려준 input/output/total 토큰 누계. 재시도·잘못된 출력에서 제공된 사용량도 포함합니다. usageMetadata가 없으면 0이며 추정하지 않습니다. total에는 제공자 내부 토큰이 포함될 수 있어 input+output과 다를 수 있습니다. 금액·청구서 지표가 아닙니다.
- api·worker가 같은 DB에 원자적으로 집계하고 API의 내부 토큰으로 보호된 `/internal/v1/metrics`에서 노출합니다. worker 직접 HTTP 포트는 필요하지 않습니다. 여러 API replica에서 같은 DB 총합을 노출하므로 수집기는 하나의 논리 대상만 scrape하거나 replica 간 중복 합산을 피해야 합니다.
- 기록은 호출 완료 시 최대 250ms 및 남은 전체 기한 내에서 best effort로 수행합니다. 프로세스 강제 종료·기한 소진·DB 장애에는 누락될 수 있으며 정확한 과금 정산에 쓰지 않습니다. 요청 원문·actor·토큰·동적 모델명은 라벨에 넣지 않습니다.
- CN 배포 후속: [이슈 #25](https://github.com/kdt-ureka/ureka-chat/issues/25), 상세 체크리스트는 [배포 인계](docs/deployment-handoff.md)를 따릅니다. Helm·ESO·NetworkPolicy의 실제 구현/클러스터 적용은 CN 후속이며 아직 완료가 아닙니다.


## 병합된 JWT·actor 계약 반영

기준은 [JWT·actor 계약](../ureka-docs/api/JWT_actor_계약_v1.0.md) 3·4·8절입니다. guest의 actor_id 누락 호환은 제공하지 않습니다. 관리자 roles는 chat의 회원/비회원 구분이나 소유권을 바꾸지 않습니다.

탈퇴 정리는 한 번 요청하고 실패 시 같은 cleanupRequestId로 재시도합니다. 로컬 삭제와 COMPLETED 기록을 커밋한 뒤 204를 반환하며, 완료된 동일 요청은 삭제·완료시각 갱신 없이 204를 반환합니다. 지연 정리 단계를 추가하지 않습니다. chat은 기존 정리 기록과 로컬 잠금으로 이후 쓰기·늦은 worker 결과를 계속 차단합니다. 비회원 데이터의 회원 이관은 하지 않습니다.


## worker 유휴 반복 설정

| 환경변수 | 기본값 | 용도 |
|---|---:|---|
| CHAT_WORKER_POLL_INTERVAL_SECONDS | 0.5 | 일감이 없을 때만 대기하는 초수 |
| CHAT_WORKER_MAINTENANCE_INTERVAL_SECONDS | 5 | 만료 비회원·오래된 추천·만료 멱등 키 정리 주기(초) |

두 값은 양수·유한수만 허용하며 worker 시작 시 읽습니다. 변경 후 worker를 재시작해야 합니다. Compose에서는 같은 이름의 환경변수나 저장소 .env로 조절하며, CN 배포에서는 worker 컨테이너 환경에 주입합니다.

시작 시 정리를 한 번 수행하고, 다음 주기는 정리 완료 시점의 단조 시계를 기준으로 잡습니다. 일감 처리 후에는 폴링 대기 없이 즉시 다음 일감을 확인합니다. 정리와 일감 처리는 동일 루프에서 순차 실행하므로 진행 중 작업·정리가 길면 다음 정리도 늦어지며 밀린 횟수를 몰아서 실행하지 않습니다.

기존 15초 처리 기한과 오래된 추천 판정 기준은 유지합니다. 새 요청 발견까지의 대기와 선행 작업·정리 시간도 접수 후 기한을 소모하므로 큰 폴링값은 응답/타임아웃에 영향을 줍니다. 만료 데이터 정리 반영은 다음 정리 실행까지 지연될 수 있습니다. 기본값에서 빈 상태의 SQL은 단순 계산상 초당 약40개에서 약2.6개로 줄지만 실제 CPU·DB 부하·응답 지연·AWS 비용은 배포 환경에서 실측해야 합니다.
