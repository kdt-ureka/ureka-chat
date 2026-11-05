# ureka-chat

> 공통 기준 문서(요구사항·API 계약·ERD·아키텍처·개발 규칙)는 [kdt-ureka/ureka-docs](https://github.com/kdt-ureka/ureka-docs)에 있습니다. 이 저장소 문서와 다르면 ureka-docs가 기준입니다. Docker 등 공통 가이드는 [ureka-docs/guides](https://github.com/kdt-ureka/ureka-docs/tree/main/guides)를 봅니다.

Ureka 대화·설정·추천 API 호출 서비스의 초기 실행 기반입니다.

Kotlin 1.9.25 / Spring Boot 3.5.16 / Java 21 / Gradle 8.14.5를 사용합니다. JPA·Redis·Security·Flyway는 필요한 기능과 DB 계약을 구현할 때 추가합니다.

## Docker로 실행 (기본)

Docker가 실행 중인 상태에서 이 저장소 폴더 안에서 실행합니다.

로컬에 Java나 Gradle을 별도로 설치할 필요가 없습니다. Dockerfile이 Java 21 환경에서 테스트와 애플리케이션 빌드를 수행합니다.

```sh
docker build -t ureka-chat:local .
docker run --rm -p 127.0.0.1:8082:8080 ureka-chat:local
```

실행 후 별도 터미널에서 응답을 확인합니다.

```sh
curl -fsS http://localhost:8082/healthz
curl -fsS http://localhost:8082/readyz
curl -fsS http://localhost:8082/internal/bootstrap
```

- 컨테이너 내부 포트는 8080, 호스트 포트는 8082입니다.
- 실행 중인 터미널에서 `Ctrl+C`로 종료하면 컨테이너가 삭제됩니다.
- 코드를 변경하면 이미지를 다시 빌드하고 컨테이너를 다시 실행합니다.
- 호스트 포트가 사용 중이면 `127.0.0.1:8082:8080`의 `8082`와 확인 주소를 함께 변경합니다.

## Java 21로 직접 실행 (선택)

IDE 디버깅이나 로컬 개발 시 사용할 수 있습니다. Docker 실행과 별도의 실행 방법입니다.

로컬 JDK 21이 필요합니다. `java -version`과 `./gradlew --version`에서 Java 버전을 확인하고, 필요하면 IDE의 Gradle JVM 또는 `JAVA_HOME`을 JDK 21로 설정합니다. Gradle은 저장소에 포함된 Wrapper를 사용합니다.

```sh
./gradlew test bootJar
./gradlew bootRun
```

기본 접속 주소는 `http://localhost:8080`입니다. 다른 서비스를 함께 실행한다면 포트를 지정할 수 있습니다.

```sh
./gradlew bootRun --args='--server.port=8082'
```

Windows에서는 `gradlew.bat`를 사용합니다. 서버는 `Ctrl+C`로 종료합니다.

## 현재 구현 범위와 주의 사항

- `/healthz`: 프로세스 생존 상태를 확인합니다.
- `/readyz`: 현재 앱 준비 상태를 확인합니다. DB·Redis·다른 서비스 의존성 검사는 포함하지 않습니다.
- `/internal/bootstrap`: 초기 실행 확인용입니다. 실제 업무 API가 아니며 외부 Ingress에 노출하지 않습니다.
- 실제 대화·설정·추천 API 연동, 인증·권한, DB·Redis 연결은 후속 구현입니다.
- DB 스키마를 자동 생성하지 않습니다. ERD 협의 후 migration과 연결을 추가합니다.
- 통합 Compose는 별도 로컬 개발 환경 묶음에서 관리하며 이 저장소에는 포함하지 않았습니다.

## 협업 및 배포 원칙

- 작업 브랜치 → PR → main을 사용하며 develop 브랜치는 두지 않습니다.
- dev/prod는 GitOps 환경별 설정으로 구분합니다.
- main 병합은 prod 배포를 뜻하지 않습니다.
