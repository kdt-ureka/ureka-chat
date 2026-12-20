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

미지원 조건 안내는 전용 PostgreSQL에서 다음 합성 응답 테스트로 확인할 수 있습니다.

```sh
docker compose run --build --rm test python -m pytest -q tests/test_rag_result.py -k condition_notice
docker compose run --rm test python -m pytest -q tests/integration/test_chat_flow.py -k condition_notice
```

첫 명령은 recommend 응답 검증과 안내 문구를, 두 번째는 SSE·저장·후속 요청 복원을 확인합니다.

## 구현 범위

- API-CHAT-004·005: 시스템/본인 커스텀 목록, 회원당 하나 생성. 커스텀 생성·취향 수정은 `genreIds` 배열이 필수이며 빈 배열도 허용합니다. 장르·OTT·시대·국가가 모두 비면 AI 호출 없이 기본 정보로 CUSTOM(유레카)을 저장합니다. 시스템 추천은 유효 장르 최소 3개를 유지합니다.
- API-CHAT-006: 이름 단독·취향 단독·동시 수정과 기존 대화 유지. 이름은 NFC/trim 후 1~20자이며 줄바꿈을 허용하지 않습니다.
- API-CHAT-008·010: 시스템 장르 추천, 별도 한도, 직전 다음 한 번 제외, 검증된 시청처 링크와 멱등 시청 기록.
- API-CHAT-011~013: 소유자 대화 목록·대화·메시지 페이지 조회.
- API-CHAT-014~016: 회원 커스텀 채팅 SSE, 상태 복구, 한도 조회. 시스템 자유 채팅은 후속 Should.
- 내부 subject-cleanups: 탈퇴/비회원 만료 삭제, 중복 처리, 늦은 작업 차단. 차단 기록은 안전한 제거 조건이 확정되기 전 삭제하지 않습니다.
- 접수와 차감은 원자적이며 접수 후 실패해도 차감합니다. PostgreSQL worker lease와 전체 15초 기한을 사용하며 HTTP 연결 종료가 작업을 취소하지 않습니다.
- `/healthz`는 생존, `/readyz`는 DB 연결과 추천 마감 예약 설정, `/internal/v1/metrics`는 지표 전용 Bearer 토큰으로 보호한 지표입니다. 원문·토큰·actor ID를 지표에 넣지 않습니다.

이번 범위에서 제외한 API/입력은 OpenAPI에 새 기능으로 노출하지 않습니다. 프론트엔드, 실제 recommend RAG 검색 연동과 content DB 직접 접근, 마이페이지·관심 없음·사용자 대화 삭제·일반 시스템 채팅·배포·성능 합격 기준은 포함하지 않습니다. 선택 조건은 계약대로 보존/전달하지만 실제 검색 함수의 러닝타임 적용은 제공자 계약 변경과 실제 연동 검증이 필요합니다. `isAdult=true` 작품은 제외하고 19세 등급 자체는 허용합니다.

## 응답·후속 요청 계약

추천 item은 `{content, reason, watchProviders, externalRating}`의 중첩 구조입니다. 평점이 없으면 null을 유지합니다. 공개 시간은 +09:00으로 보내고 DB는 UTC로 유지합니다. 기존 로컬 snapshot의 평탄한 카드는 조회 adapter에서 새 형식으로 변환하므로 기존 대화를 삭제할 필요가 없습니다.

후속 요청에는 같은 actor/persona/대화에서 마지막으로 완료된 RECOMMEND·CLARIFY의 검증된 `interpretation-v1` 상태만 전달합니다. 원문 대화 이력·페르소나 지시는 recommend에 보내지 않습니다. OUT_OF_SCOPE·실패는 직전 상태를 덮어쓰지 않습니다. finalOverrides.excludeWatched=true이면 본인 시청 ID를 직전 제외 목록과 합쳐 검색 전에 전달합니다(합집합1000개 초과는400). 화면/이전 조건만으로 선제 제외하지 않습니다. 화면 조건과 finalOverrides는 합치지 않고 보내며, recommend가 `finalOverrides > 이번 명시 텍스트 > 이번 화면 조건 > 이전 해석` 순서로 결정합니다. 직전 비어 있지 않은 성공 추천을 다음 추천에서 제외합니다. 0~2편 부족은 안내와 함께 정상 저장하고, 제공자 오류나 계약 위반을 정상 0편으로 바꾸지 않습니다.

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
| CHAT_METRICS_TOKEN | 지표 전용 토큰. Prometheus는 `Authorization: Bearer <token>`으로 전송 |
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


## recommend-rag-v1 역할 분담

기준: [ureka-docs PR #48](https://github.com/kdt-ureka/ureka-docs/pull/48).

모든 채팅 입력은 recommend에 한 번 전달합니다. recommend가 질문 해석·검색·최종 추천 사유를 담당하고 chat은 인증·한도·멱등성·상태 보존·content 상세 조립·저장·SSE를 담당합니다. 일반 채팅 해석/답변 AI와 이전 search-v2 경로는 제거했습니다. 추천 범위 밖은 고정 M3 안내, 제목 검색은 TITLE_SEARCH_UNAVAILABLE 안내로 응답합니다. 페르소나 생성 AI는 유지합니다.

recommend 응답은 strict `recommend-rag-v1` 계약으로 검증합니다. 카드 중복·비정규 UUID·빈 사유·잘못된 분기/개수/출처/상태를 거절합니다. 추천 사유와 aiGenerated·실행 버전을 저장하고 재조회에서도 보존합니다. 상세가 누락·삭제되거나 성인 콘텐츠이면 제외하고 부족 안내를 추가합니다. 링크·상세는 content 조회 값만 사용합니다. 완성 결과를 저장한 뒤 SSE로 보내며 토큰 스트리밍은 제공하지 않습니다.

전체 기한은 상세 조회·검증·저장까지 포함해 15초입니다. `RECOMMEND_COMPLETION_RESERVE_SECONDS`를 명시해야 하며 recommend에는 전체 마감에서 이 시간을 뺀 deadlineAt을 전달합니다. 값은 0보다 크고 15보다 작아야 하며 운영 기본값은 정하지 않았습니다. 미설정은 readyz 503이며 추천 호출을 시작하지 않습니다. 기본 Compose의 2초는 합성 스모크용 값입니다. chat은 recommend HTTP를 재시도하지 않습니다. recommend의 400 허용 오류 코드는 그대로 전달하며 504는 AI_TIMEOUT, 503은 AI_UNAVAILABLE, 계약 위반은 502 AI_UPSTREAM_ERROR입니다.

기본 Compose는 recommend RAG와 페르소나 생성 모두 모의 서버를 사용합니다. `안녕`은 고정 범위 밖 안내이며 실제 recommend의 언어 분류 품질을 검증하는 fixture가 아닙니다. 실제 recommend가 rag-v1을 제공하기 전에는 기존 서비스와 호환되지 않습니다. 전환은 recommend mock 확인 → chat 호출/AI 제거를 함께 배포 → 실제 검증 순서입니다. 롤백은 호환되는 이전 이미지·설정 묶음으로 하고 일반 채팅 차단을 유지할 수 없으면 추천 유입을 중단합니다.

실제 **페르소나 생성 AI만** 사용하려면 AI_API_KEY를 secret으로 넣고 다음 override를 적용합니다.

```sh
docker compose -f compose.yaml -f compose.ai.yaml up -d api worker
```

| 설정 | 기본/의미 |
|---|---|
| RECOMMEND_COMPLETION_RESERVE_SECONDS | 필수, 0 < 값 < 15. 상세·검증·저장 예약 시간 |
| AI_MODE | 일반 실행 disabled, 기본 Compose local-fixture, 실제 override gemini |
| AI_API_KEY | 페르소나 생성용. 기본 없음, secret 주입 |
| AI_BASE_URL | Gemini 공식 호스트. local-fixture에서만 모의 주소 허용 |
| AI_PERSONA_MODEL | gemini-3.1-flash-lite |
| AI_MAX_ATTEMPTS | 페르소나 생성 호출 기본3, 최초 포함1~4, 성공 즉시 종료 |

취향을 하나 이상 선택한 페르소나 생성은 persona-v1 프롬프트와 엄격한 구조화 응답을 사용합니다. app.ai의 ai_attempt 로그에는 요청 번호·단계·모델·프롬프트·시도·HTTP 상태·검증 오류 라벨만 기록합니다. 원문·실제 잘못된 값·토큰·actor ID는 기록하지 않습니다. recommend의 계측은 검증된 응답 metadata로 별도 저장하며 chat AI 호출로 중복 집계하지 않습니다.

실제 검색/embedding 데이터·content의 TV 필터 계약은 별도 확인이 필요합니다. 이 저장소의 합성 HTTP 테스트 통과는 실제 검색·AI 품질·평가 통과를 뜻하지 않습니다. recommend 구현은 담당자 나종원 영역이며 이 PR에서 변경하지 않습니다.

내부 인증 환경변수는 `INTERNAL_SERVICE_TOKEN`을 사용합니다. 기존 `INTERNAL_TOKEN`은 전환 기간에만 대체값으로 허용하며 사용 시 값 없이 폐기 예정 경고를 기록합니다. 두 변수가 함께 있으면 새 변수가 우선하며, 새 변수가 빈 값이어도 이전 값으로 대체하지 않습니다. HTTP 헤더 `X-Internal-Token`은 유지합니다.

`/internal/v1/metrics`를 수집하려면 chat API와 Prometheus에 같은 지표 전용 Secret을 설정합니다.
Prometheus는 `Authorization: Bearer <token>`으로 보내야 하며, 토큰 미설정·누락·불일치 시 401을 반환합니다.
이미 수집 중인 환경에서는 chat 이미지와 Prometheus 인증 설정을 같은 배포 일정에 반영합니다.


## PR #12 관측·배포 인계

- API 문서(`/docs`, `/redoc`, `/openapi.json`, Swagger OAuth redirect)는 `API_DOCS_ENABLED=false`가 기본이며 404로 응답합니다. 로컬 Compose만 true로 켭니다. 변경한 환경변수는 프로세스 재시작 후 반영합니다.
- 외부 Gemini 호출에는 내부 `X-Request-Id`를 보내지 않습니다. 내부 서비스 호출의 추적 헤더는 유지합니다.
- Alembic `0002_llm_metrics`를 api·worker 시작 전에 적용합니다. 추가 테이블은 개인정보가 없는 운영용 집계이며 업무 ERD 테이블을 변경하지 않습니다.
- `ohp_llm_calls_total{stage,outcome}`: 논리 AI 호출 수. `ohp_llm_attempts_total{stage,outcome}`: 실제 HTTP 시도 수(재시도 포함). 새 호출의 stage는 persona, outcome은 success/failure입니다. 이전 interpret/answer 집계는 과거 기록으로 남습니다.
- `ohp_llm_tokens_total{stage,outcome,type}`: 제공자가 응답에 알려준 input/output/total 토큰 누계. 재시도·잘못된 출력에서 제공된 사용량도 포함합니다. usageMetadata가 없으면 0이며 추정하지 않습니다. total에는 제공자 내부 토큰이 포함될 수 있어 input+output과 다를 수 있습니다. 금액·청구서 지표가 아닙니다.
- api·worker가 같은 DB에 원자적으로 집계하고 API의 지표 전용 토큰으로 보호된 `/internal/v1/metrics`에서 노출합니다. worker 직접 HTTP 포트는 필요하지 않습니다. 여러 API replica에서 같은 DB 총합을 노출하므로 수집기는 하나의 논리 대상만 scrape하거나 replica 간 중복 합산을 피해야 합니다.
- 기록은 호출 완료 시 최대 250ms 및 남은 전체 기한 내에서 best effort로 수행합니다. 프로세스 강제 종료·기한 소진·DB 장애에는 누락될 수 있으며 정확한 과금 정산에 쓰지 않습니다. 요청 원문·actor·토큰·동적 모델명은 라벨에 넣지 않습니다.
- CN 배포 후속: [이슈 #25](https://github.com/kdt-ureka/ureka-chat/issues/25), 상세 체크리스트는 [배포 인계](docs/deployment-handoff.md)를 따릅니다. Helm·ESO·NetworkPolicy의 실제 구현/클러스터 적용은 CN 후속이며 아직 완료가 아닙니다.


## 병합된 JWT·actor 계약 반영

기준은 [JWT·actor 계약](../ureka-docs/api/JWT_actor_계약_v1.0.md) 3·4·8절입니다. guest의 actor_id 누락 호환은 제공하지 않습니다. 관리자 roles는 chat의 회원/비회원 구분이나 소유권을 바꾸지 않습니다.

탈퇴 정리는 한 번 요청하고 실패 시 같은 cleanupRequestId로 재시도합니다. 로컬 삭제와 COMPLETED 기록을 커밋한 뒤 204를 반환하며, 완료된 동일 요청은 삭제·완료시각 갱신 없이 204를 반환합니다. 지연 정리 단계를 추가하지 않습니다. chat은 기존 정리 기록과 로컬 잠금으로 이후 쓰기·늦은 worker 결과를 계속 차단합니다. 비회원 데이터의 회원 이관은 하지 않습니다.

chat#36 리뷰 후속 계약: [docs#50](https://github.com/kdt-ureka/ureka-docs/pull/50) 승인/병합 전입니다. 실행 단계는 interpret/embedding/search/generate/backfill만 허용하며 M5의 고정 안내는 “요청 조건에 가까운 작품이에요.”입니다. 해석 후 조건부 시청 제외의 검색 전 전달은 [docs#51](https://github.com/kdt-ureka/ureka-docs/issues/51)에서 정합니다.

## 마이페이지와 대화 삭제

- `GET /api/chat/v1/users/me/activity`: 회원 본인의 시청 클릭 작품 수(`watchedCount`).
- `GET /api/chat/v1/users/me/preferences`: 회원의 장르·시대와 활성 이용 OTT 조회. 커스텀 페르소나가 없으면 장르·시대는 빈 배열.
- `PATCH /api/chat/v1/users/me/preferences`: `{ "ottProviderIds": [] }` 형태로 회원 이용 OTT만 변경. 빈 배열은 OTT 추가 필터 해제. 카탈로그의 유효한 UUID를 중복 없이 받고, 조회/검증 실패 시 저장값을 보존.
- `GET /api/chat/v1/conversations`: 회원 본인 대화 목록과 사용량(`conversationCount`, `conversationLimit`)을 조회합니다.
- `POST /api/chat/v1/conversations/chat-requests`: `Idempotency-Key`와 함께 `{"conversationId":null,"text":"SF 작품 추천해 줘"}`를 보내 첫 메시지로 대화를 만듭니다. 후속 메시지는 응답의 대화 ID를 사용합니다. 대화는 회원당 최대 10개입니다.
- `GET /api/chat/v1/conversations/{conversationId}`로 메시지를 조회하고 `PATCH`로 제목을 변경합니다. `DELETE`는 삭제하면 204, 답변 생성 중이면 409 `CHAT_REQUEST_IN_PROGRESS`를 반환합니다.

대화 삭제는 메시지·요청·연결된 추천 결과와 채팅 멱등 기록을 정리하고, 페르소나·취향·시청 기록·사용량은 유지합니다. 접수/worker 저장과 같은 actor 잠금으로 직렬화합니다. 마이페이지 API는 회원만 사용하며 기존 JWT 규칙을 따릅니다. 이용 OTT의 기준은 `chat.user_ott_providers`이고, 변경은 이후 접수된 추천에 적용됩니다. 이미 접수된 요청의 snapshot은 바꾸지 않습니다. 추가 환경변수나 DB migration은 없습니다.

## worker 유휴 반복 설정

| 환경변수 | 기본값 | 용도 |
|---|---:|---|
| CHAT_WORKER_POLL_INTERVAL_SECONDS | 0.5 | 일감이 없을 때만 대기하는 초수 |
| CHAT_WORKER_MAINTENANCE_INTERVAL_SECONDS | 5 | 만료 비회원·오래된 추천·만료 멱등 키 정리 주기(초) |

두 값은 양수·유한수만 허용하며 worker 시작 시 읽습니다. 변경 후 worker를 재시작해야 합니다. Compose에서는 같은 이름의 환경변수나 저장소 .env로 조절하며, CN 배포에서는 worker 컨테이너 환경에 주입합니다.

시작 시 정리를 한 번 수행하고, 다음 주기는 정리 완료 시점의 단조 시계를 기준으로 잡습니다. 일감 처리 후에는 폴링 대기 없이 즉시 다음 일감을 확인합니다. 정리와 일감 처리는 동일 루프에서 순차 실행하므로 진행 중 작업·정리가 길면 다음 정리도 늦어지며 밀린 횟수를 몰아서 실행하지 않습니다.

기존 15초 처리 기한과 오래된 추천 판정 기준은 유지합니다. 새 요청 발견까지의 대기와 선행 작업·정리 시간도 접수 후 기한을 소모하므로 큰 폴링값은 응답/타임아웃에 영향을 줍니다. 만료 데이터 정리 반영은 다음 정리 실행까지 지연될 수 있습니다. 기본값에서 빈 상태의 SQL은 단순 계산상 초당 약40개에서 약2.6개로 줄지만 실제 CPU·DB 부하·응답 지연·AWS 비용은 배포 환경에서 실측해야 합니다.
chat#36 리뷰 후속 계약: [docs#50](https://github.com/kdt-ureka/ureka-docs/pull/50)에 반영되었습니다. 실행 단계는 interpret/embedding/search/generate/backfill만 허용하며 M5의 고정 안내는 “요청 조건에 가까운 작품이에요.”입니다. 해석 후 조건부 시청 제외의 검색 전 전달은 [docs#51](https://github.com/kdt-ureka/ureka-docs/issues/51)에서 정합니다.

### 비회원 장르 추천 공유 상한과 긴급 중단

- `GUEST_GENRE_DAILY_LIMIT`의 기본값은 200건입니다. 개인 한도와 동일한 KST 일자를 사용합니다. 상한 변경은 API를 롤링 재시작한 뒤 전 replica에서 설정이 일치하는지 확인합니다. 더 낮은 상한으로 바꿀 때 즉시 적용해야 하면 전환 중 유료 호출을 중단합니다.
- 배포 전 `alembic upgrade head`를 실행합니다. 운영 DB 권한이 있는 CN 담당자는 아래 변경을 커밋해 공유 중단 상태를 전환합니다. `false`로 복구할 수 있습니다.

```sql
UPDATE chat.paid_call_control SET paused = true WHERE singleton;
```

- 신규 유료 호출 직전에 중단 상태를 읽습니다. 이미 시작된 공급자 작업은 기존 기한 안에서 완료합니다. 공유 상태 조회 장애는 신규 호출을 거부합니다.
- 인증된 `/internal/v1/metrics`의 `chat_guest_genre_daily_used`, `chat_guest_genre_daily_limit`, `chat_paid_call_rejections_total`은 replica 간 공유 값입니다. 스크레이프에서 합산하지 않습니다. DB 장애로 카운터 기록도 실패하면 사유를 로그에 남깁니다.

```sh
docker compose run --build --rm test python -m pytest tests/integration/test_guest_genre_budget.py -q
```

### SQS worker mode (EKS trial)

DB polling remains the default. For the EKS trial, apply Alembic migrations before
starting the API and worker with matching `CHAT_WORKER_MODE=sqs` and
`CHAT_SQS_QUEUE_URL`. Use the standard AWS SDK credential chain and region
configuration. Both processes verify queue access at startup. The API publishes
from the transactional outbox, and the worker receives only queue-addressed jobs.
The original request deadline also covers queue delay and publish retries.
Use the [transition and rollback procedure](https://github.com/kdt-ureka/ureka-docs/pull/117)
before switching either process. The authenticated metrics endpoint reports queue
wait, redeliveries, publish failures, and unpublished outbox count and age.

The separate `RECOMMEND_WATCHED_CONTENT_IDS_ENABLED` flag defaults to false. Enable it
only after all target Recommend instances accept `watchedContentIds`.

### 조건 안내 후속 요청 검증

Chat은 Recommend 안내 6종을 검증하고 저장합니다. 후속 필드 전송은
`CHAT_RECOMMEND_NOTICE_CONTEXT_ENABLED`를 기본 `false`로 둡니다. 모든 Recommend
인스턴스가 새 요청 필드를 수신할 수 있을 때 Chat API와 worker에 함께 적용합니다.

고정 Recommend 커밋 `46d6618ca423b8a640fd31c0a08b954a1b496d94`을
`../ureka-recommend`에 체크아웃한 뒤, 전용 PostgreSQL과 두 서비스의 실제 계약 경계를 검증합니다.
모델과 카탈로그에는 합성 응답을 사용합니다.

```sh
docker compose run --build --rm \
  -v "$PWD/../ureka-recommend:/recommend:ro" \
  -e TEST_RECOMMEND_CHECKOUT=/recommend test \
  python -m pytest -q tests/integration/test_recommend_notice_compatibility.py
```

### 클릭 취향 요약 전달

`CHAT_CLICK_PREFERENCE_ENABLED`의 기본값은 `false`입니다. content의 INT-CONTENT-005와 recommend의
`clickPreference` 수신 배포를 확인한 뒤 켭니다. 켜면 회원의 채팅 추천에서만 recommend 호출 전 요약을 최대
500ms 동안 조회합니다. 비어 있거나 유효하지 않은 요약, 조회 실패 또는 시간 초과는 요약 없이 진행합니다.
요약은 저장하거나 로그에 남기지 않습니다.

`CHAT_PREFERENCE_EVENTS_ENABLED`의 기본값은 `false`입니다. 회원의 보러 가기·관심 없음 기록을
content의 INT-CONTENT-004로 통지하는 설정입니다. 환경별로 content API와 프론트 추천 카드의
`recommendationRunId` 전송을 확인한 뒤 켭니다. 통지는 chat 저장 커밋 후 최대 500ms 동안 한 번만 시도합니다.

### DB 연결 풀

API와 worker는 각 프로세스에서 연결을 재사용합니다. 기본 상한은 API 5개, worker 3개입니다.
파드당 프로세스가 여러 개면 프로세스마다 상한이 적용됩니다.

| 환경변수 | 기본값 |
|---|---|
| `CHAT_API_DB_POOL_SIZE` | 5 |
| `CHAT_WORKER_DB_POOL_SIZE` | 3 |
| `CHAT_DB_MAX_OVERFLOW` | 0 |
| `CHAT_DB_POOL_TIMEOUT_SECONDS` | 3 |
| `CHAT_DB_POOL_PRE_PING` | true |

### 온보딩 선호 국가

커스텀 페르소나의 `countryCodes`는 content 카탈로그의 국가 선택지로 검증합니다. 취향
수정에서 생략하면 기존 값을 유지하고, 빈 배열을 보내면 초기화합니다. 기존 `eraIds`는
전환 기간에 계속 받습니다.

`CHAT_COUNTRY_PREFERENCES_ENABLED`는 채팅 추천의 recommend 요청에 선호 국가를 넣는
설정이며 기본값은 `false`입니다. 환경별로 content의 국가 선택지와 recommend의 새 필드
수신을 확인한 뒤 chat API·worker에 적용하고, 프런트의 국가 전송을 켭니다.

### 체류시간 Agent 브라우저 API

`CHAT_AGENT_PERSON_ENABLED`의 기본값은 `false`입니다. 환경별 recommend가
`person`과 `personRefs`를 지원한 뒤에만 켭니다. 전송을 꺼도 이미 저장된 해석은
후속 요청에 복원되므로, 두 서비스의 수신 지원을 유지합니다. 세부 계약은
[ureka-docs #193](https://github.com/kdt-ureka/ureka-docs/pull/193)을 따릅니다.

API-CHAT-018은 방문별 판단을 예약하고 `AGENT_BASE_URL`의 INT-AGENT-001을 호출합니다.
API-CHAT-019는 제안을 접수하며 API-CHAT-015로 결과를 조회합니다. 첫 Agent 요청에는
공개 사용자 메시지가 없어 상태 조회의 `userMessageId`가 `null`입니다.

브라우저 연동을 켜기 전에 `0007_agent_browser` 마이그레이션을 먼저 적용하고 chat API와
worker를 교체합니다. API에서 Agent 주소와 내부 토큰으로 통신할 수 있는지 확인합니다.
마이그레이션을 되돌리려면 먼저 공개 사용자 메시지 없이 만든 요청이 없는지 확인해야 합니다.

### 줄거리 찾기 수신

chat은 줄거리 찾기의 추천 카드와 조건 안내를 받아 이력에 저장하고 다음 요청에 복원합니다.
recommend의 줄거리 찾기 스위치를 켜기 전에 모든 chat API·worker에 이 수신기를 배포하고,
`RECOMMEND_WATCHED_CONTENT_IDS_ENABLED`로 시청 목록을 분리 전송하는지 확인합니다.
조건 안내 뒤 복원 정보를 보내려면 기존 안내 문맥 전송 설정도 활성화해야 합니다.
