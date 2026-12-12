# PVA 요청별 멀티에이전트 오케스트레이션

자연어 요청을 해석해 바로 답하거나, 필요한 역할과 선행 작업을 정한 뒤 브라우저에서 실행할 수 있는 HTML 도구를 제작합니다. 역할마다 별도 모델 호출을 사용하며 각 작업의 결과를 후속 담당에게 전달합니다. 발행 전 Chromium으로 입력, 버튼, 예상 출력을 검사합니다.

[실제 사용 시연](https://q53030-droid.github.io/pva-verifier-mcp/demo/)

## 실행

Python 3.12와 Chromium을 설치한 뒤 `python app.py`를 실행하면 로컬 웹 화면이 열립니다(기본 주소 `http://127.0.0.1:8765`). `BMA_MODEL_URL`, `BMA_MODEL`, `BMA_API_KEY` 환경 변수로 OpenAI 호환 작업 모델을 연결합니다. 모델이 JSON Schema 응답을 지원하면 `BMA_STRUCTURED=1`을 사용할 수 있습니다. 브라우저가 자동 감지되지 않으면 `PVA_CHROMIUM`에 실행 파일 경로를 설정합니다.

MCP 서버는 루트 Dockerfile을 빌드해 컨테이너 포트 8000의 `/mcp`에서 실행합니다. 주 도구는 `fulfill_request`입니다. 같은 서비스로 연결되는 HTTPS 원점이 있으면 `PVA_PUBLIC_BASE_URL`을 설정해 결과 링크를 제공할 수 있습니다. 기본 설정은 동작 확인을 통과한 HTML을 반환합니다. 데이터 영속성이 필요하면 `/var/lib/pva`를 쓰기 가능한 볼륨에 연결합니다. 실제 자격 증명은 호스트의 시크릿 관리 기능으로 전달합니다.

## Be My Agent 작업 모델

작업용 Agent에는 채팅 입력 → 운영자 제공 모델 → 채팅 출력을 연결합니다. 각 역할은 자체 입력만 사용합니다. 작업용 Agent에서 세션 기록, 세션 작업 공간, MCP 도구는 비워 둡니다. 모델 지시문은 “입력의 instruction에 따라 data를 처리하고 response_schema에 맞는 JSON 객체 하나만 출력한다”로 설정합니다.

작업용 Agent를 배포하고 MCP 컨테이너에 `BMA_PROVIDER=bemyagent`와 `BMA_WORKER_URL`(작업용 Agent의 HTTPS 운영 주소와 `/agent/v1/run` 경로)을 설정합니다. `BMA_WORKER_KEY`는 해당 Agent만 호출할 수 있는 키를 런타임 시크릿으로 전달합니다. PVA가 계획과 역할별 작업을 최대 두 건씩 동시에 호출합니다. [공식 Endpoint 안내](https://docs.be-myagent.ai/provider-guide/testing/endpoints)

## 구성

`dynamic_workflow.py`는 역할 계획과 실행 순서를 관리하고, `portable_runtime.py`와 `portable_app.html`은 결과 HTML을 구성합니다. `dynamic_verify.py`는 브라우저 동작을 확인합니다. 웹 화면과 MCP 모두 `production_service.py`에서 같은 실행 흐름을 사용합니다.
