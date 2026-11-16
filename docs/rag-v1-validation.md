# recommend-rag-v1 chat 소비자 검증

기준: 병합된 [docs#48](https://github.com/kdt-ureka/ureka-docs/pull/48), docs main `f218313`. chat 변경 기준은 `f172e43`이다. 검증일은 2026-11-16이며 합성 데이터만 사용했다.

## 보호하는 경계

| 대상 | 보호 대상·이유 | 검증 |
|---|---|---|
| 공개 요청 → recommend | 사용자 원문 이력·개인 식별자 누출 방지 | 허용 필드만 전송, 이전 해석/화면/최종 수정 분리, 장르 query=null·취향 필수 필드 |
| recommend → chat | 잘못된 AI 출력의 저장 방지 | UUID·null·분기·개수·근거 enum·상태 버전/바이트 상한·유한 계측, 오류 400/502/503/504 구분 |
| worker → 저장·재조회·SSE | 중복 차감·유실·대체 결과 오표시 방지 | 기존 JWT·소유권·한도·멱등·삭제 장벽 회귀, 이전 해석과 CLARIFY 유지, OUT_OF_SCOPE의 상태 덮어쓰기 차단 |
| 기한·페르소나 | 저장 예산 침범과 기존 생성 기능 회귀 방지 | recommend 예약 마감/진행 중 취소, HTTP 단일 호출, 일반 chat AI 0회, persona 구조화 응답·실패 시도/안전 로그 |

전체 suite는 전용 PostgreSQL 18과 HTTPX transport를 사용한다. 별도 HTTP 스모크는 API·worker·합성 recommend/content·JWT로 실행하고 연결 종료 후에도 저장·재조회가 완료되는 것을 확인한다. 실행 명령은 README의 검증/로컬 실행 절차를 따른다.

일반 AI 경로가 실행되는 실패와 시스템 장르 취향 필드 누락, TV 조건 무시 안내 누락을 각각 assertion 실패로 두 번 확인한 뒤 수정했다. 실제 코드 mutation 검사는 실행 AC 27개를 각각 두 번 검증해 모두 GUARDED를 관측했다. 신규 테스트 함수 25개의 AC 등록도 확인했다. 검증 통과는 해당 mutant를 탐지한다는 뜻이며 모든 parameterized 경계·실제 모델 품질을 증명하지 않는다. OUT_OF_SCOPE와 이전 RECOMMEND의 effectiveConditions가 같으면 잘못된 상태 덮어쓰기를 놓칠 수 있어 서로 다른 값으로 검사한다.

## 전환 전 남은 검증

- recommend 구현은 나종원 담당이다. 이 변경은 합성 rag-v1 제공자로 검증했으며 현재 search-v2 서비스와 호환되지 않는다. 두 경로의 상시 병행을 두지 않는다.
- 외부 API/배포 설정에는 `RECOMMEND_COMPLETION_RESERVE_SECONDS`가 필요하다. 미설정은 readyz 503이다. Compose의 2초는 합성 테스트 값이며 운영값은 실측 후 결정해야 한다. ureka-local/GitOps 설정은 담당 범위에서 함께 인계한다.
- content 확장·필터 지원, 실제 후보/embedding 데이터, 매핑·정책·profile 버전 및 평가 v4 원본 준비 후 실제 검색과 품질 평가를 수행한다. mock의 빈 embeddingProfile은 실제 검색 준비 완료의 근거가 아니다.
- 시청 기록은 chat이 소유한다. finalOverrides.excludeWatched=true이면 본인 시청 ID를 검색 전에 합쳐 전달한다(합집합1000개 초과400). 나머지는 recommend가 반환한 effectiveConditions.excludeWatched에 따라 최종 카드에서 제외한다. 현재 계약만으로는 recommend의 해석 전에 자연어 시청 제외 의도를 알 수 없으므로 검색 단계의 개인 시청 기록 사전 제외나 3편 채움을 보장하지 않는다. 이 부분은 실제 연동 전 추가 계약 검토 대상이다.
- runtime 없는 TV의 근거가 사실인지, 추천 사유가 후보 사실에 충실한지, D54 보충이 적합한지는 recommend/content 및 실제 평가에서 확인한다. chat의 enum 검사는 사실성 평가를 대신하지 않는다.
- 로컬 검사에는 타입 검사/coverage 도구가 구성되어 있지 않다. AST 타입 힌트 회귀는 전체 suite에 포함된다. Trivy 이미지 보안 판정은 저장소 CI의 이미지 job에서 확인하며 로컬에서 통과했다고 표시하지 않는다.
- 코드 승인 후에도 recommend rag-v1 mock 계약 확인과 배포 순서를 준수해야 한다. 롤백은 호환 이미지·설정 묶음이며 일반 채팅 차단을 유지할 수 없으면 추천 진입을 중단한다.

## 실행 결과

- PostgreSQL 18 전체 회귀: 230 passed. 기존 Starlette/httpx 사용 중단 예정 경고 1건.
- 실제 HTTP 스모크: readiness·JWT·페르소나 생성·별도 worker·SSE·재조회·장르 추천·소켓 종료 후 완료 통과.
- Ruff check / format check, pip check, git diff check 통과.
- runtime Docker build 통과. 이미지 빌드 내부에서는 DB 미제공으로 139 passed / 91 skipped이며, 위 별도 PostgreSQL 실행에서는 skip 없이 230개를 검사했다.
- plan-acc mutation 27 AC × 2회: GUARDED 27, 미등록 신규 테스트 0, exit 0.

## chat#36 리뷰 후속

M5 고정 안내·확정 시청 제외 사전 전달·본인 actor 격리·제외 목록1000개 상한·미확정 조건의 우선순위·다섯 실행 단계 제한을 추가 검증한다. 계약 명확화 docs#50은 승인/병합 전이며, 해석 후 조건부 목록 전달은 docs#51의 미확정 범위다. 아래 기존 mutation27 결과는 최초 구현 시점의 기록이며 리뷰 후속 신규 검증은 별도 실행 기록으로 남긴다.

후속 전체 회귀는 PostgreSQL18에서243 passed. Ruff check/format·pip check·runtime build 통과(이미지 내부151 passed/92 DB skip). 시청 제외와 M5 누락은 assertion red각2회 후 수정했으며, 후속 mutation은7 AC각2회와 신규테스트6개의 등록을 확인한다. 본문 최초230/27 수치는 이 후속 변경 전 기록이다.
