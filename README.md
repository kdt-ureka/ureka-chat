# ureka-chat

> 공통 기준 문서(요구사항·API 계약·ERD·아키텍처·개발 규칙)는 [kdt-ureka/ureka-docs](https://github.com/kdt-ureka/ureka-docs)에 있습니다. 이 저장소 문서와 다르면 ureka-docs가 기준입니다. Docker 등 공통 가이드는 [ureka-docs/guides](https://github.com/kdt-ureka/ureka-docs/tree/main/guides)를 봅니다.

Ureka 대화·설정·추천 API 호출 서비스의 초기 실행 기반입니다.

Python 3.12 / FastAPI를 사용합니다. 업무 API, 인증, DB·Redis 연결, 추천 서비스 호출은 아직 구현하지 않았습니다. 필요한 라이브러리는 해당 기능과 DB 계약을 구현할 때 추가합니다.

## Docker로 실행 (기본)

Docker가 실행 중인 상태에서 이 저장소 폴더 안에서 실행합니다. 로컬에 Python이나 가상 환경을 설치할 필요가 없습니다.

```sh
docker build -t ureka-chat:local .
docker run --rm --name ureka-chat-check -p 127.0.0.1:8082:8080 ureka-chat:local
```

실행 후 별도 터미널에서 응답을 확인합니다.

```sh
curl -fsS http://127.0.0.1:8082/healthz
curl -fsS http://127.0.0.1:8082/readyz
curl -fsS http://127.0.0.1:8082/internal/bootstrap
```

- 컨테이너 내부 포트는 8080, 호스트 포트는 8082입니다.
- 빌드 중 `ruff check`·`ruff format --check`·`pytest`를 실행합니다. 하나라도 실패하면 빌드가 중단됩니다.
- 런타임 이미지에는 실행 의존성과 `app` 코드만 들어갑니다. 테스트 도구·`.env`·키는 복사하지 않습니다. 컨테이너는 비root 사용자(uid 10001)로 실행합니다.
- 실행 중인 터미널에서 `Ctrl+C`로 종료하면 컨테이너가 삭제됩니다.
- 코드를 변경하면 이미지를 다시 빌드하고 컨테이너를 다시 실행합니다.
- 호스트 포트가 사용 중이면 `127.0.0.1:8082:8080`의 `8082`와 확인 주소를 함께 변경합니다.

## 가상 환경으로 직접 실행 (선택)

IDE 디버깅이나 로컬 개발 시 사용할 수 있습니다. 팀 공통 버전은 Python 3.12입니다. `.python-version`은 버전 관리 도구용 안내 파일이며 Python을 자동 설치하지 않습니다.

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r requirements-dev.txt
python -m pip install --no-deps -e .
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8082
```

검사는 다음 명령으로 합니다.

```sh
python -m ruff check .
python -m ruff format --check .
python -m pytest -q
```

`.venv`는 커밋하지 않습니다. Docker와 로컬 서버를 같은 호스트 포트로 동시에 실행하지 않습니다.

## 의존성 고정 파일

`pyproject.toml`이 의존성 선언의 기준이고, `requirements.txt`·`requirements-dev.txt`에 실행·개발 의존성의 버전과 해시를 기록합니다. 의존성을 바꾸면 담당자가 두 파일을 다시 생성해 함께 커밋합니다. 해시는 손으로 고치지 않습니다.

이미지와 같은 Linux/Python 3.12에서 생성합니다. 로컬 Python은 필요 없습니다.

```sh
docker build -f Dockerfile.tools -t ureka-chat-tools:local .
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -v "$PWD:/workspace" ureka-chat-tools:local
```

파일은 현재 저장소에 저장됩니다. 이 컨테이너는 고정 파일 생성 도구이며 서버 실행 방식이 아닙니다. 생성 후 diff를 확인하고 Docker 빌드(검사·테스트 포함)를 다시 실행합니다.

## 환경 변수

현재 필수 환경 변수는 없으며 `.env` 없이 실행됩니다. 로컬에서 환경 파일이 필요해지면 `cp .env.example .env`로 만듭니다. 프로젝트 루트 `.env`만 읽고 상위 폴더의 `.env`는 읽지 않습니다. `.env`는 커밋하거나 이미지에 복사하지 않습니다. Docker에서는 `--env-file .env`로 필요한 값만 전달합니다.

## 현재 구현 범위와 주의 사항

| 경로 | 현재 동작 |
|---|---|
| GET /healthz | 프로세스 생존 상태 `{"status":"ok"}` |
| GET /readyz | 앱 준비 상태 `{"status":"ok"}`. DB·Redis·다른 서비스 의존성 검사는 포함하지 않음 |
| GET /internal/bootstrap | 초기 실행 확인용 `{"service":"ureka-chat","status":"bootstrap","businessFeatures":"not-implemented"}`. 업무 API가 아니며 외부 Ingress에 노출하지 않음 |

- 실제 대화·설정·추천 API 연동, 인증·권한, DB·Redis 연결은 후속 구현입니다.
- DB 스키마를 자동 생성하지 않습니다. ERD 협의 후 migration과 연결을 추가합니다.
- 통합 Compose는 별도 로컬 개발 환경 묶음에서 관리하며 이 저장소에는 포함하지 않았습니다.

## 협업 및 배포 원칙

- 작업 브랜치 → PR → main을 사용하며 develop 브랜치는 두지 않습니다.
- dev/prod는 GitOps 환경별 설정으로 구분합니다.
- main 병합은 prod 배포를 뜻하지 않습니다.
