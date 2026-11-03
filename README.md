# ureka-chat

Ureka 대화·설정·추천 API 호출 서비스의 초기 실행 기반입니다. 실제 업무 기능은 후속 구현합니다.

Kotlin 1.9.25 / Spring Boot 3.5.16 / Java 21 / Gradle 8.14.5를 사용하는 실행 기반입니다. 현재 TravelPlanner의 백엔드 기본 버전과 맞췄습니다. JPA·Redis·Security·Flyway는 필요한 기능과 DB 계약을 구현할 때 추가합니다.

```sh
./gradlew test bootJar
./gradlew bootRun
docker build -t ureka-chat:local .
docker run --rm -p 127.0.0.1:8082:8080 ureka-chat:local
```

- 컨테이너 포트: 8080, 로컬 Compose 포트: 8082
- `/healthz`: 프로세스 생존 상태
- `/readyz`: 현재 앱 준비 상태. 아직 DB·Redis·다른 서비스 의존성 검사를 포함하지 않습니다.
- `/internal/bootstrap`: 실행 기반 확인용. 실제 업무 API가 아닙니다. 외부 Ingress에 노출하지 않습니다.
- 인증·권한·업무 API·DB 연결·LLM 계측은 아직 구현되지 않았습니다.
- DB 스키마를 자동 생성하지 않습니다. ERD 협의 후 migration과 연결을 추가합니다.
- 통합 Compose는 별도 `ureka-local` 개발 환경 묶음에서 관리합니다. 이 저장소에는 아직 포함하지 않았습니다.
- 작업 브랜치 → PR → main을 사용하며 develop 브랜치는 두지 않습니다.
- dev/prod는 GitOps 환경별 설정으로 구분하며 main 병합은 prod 배포를 뜻하지 않습니다.
