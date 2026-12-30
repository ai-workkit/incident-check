# 작업 규칙

- 언어: Python. MCP 서버는 공식 SDK(`mcp`)의 lowlevel `Server`를 씀. 도구 결과와 오류 글을 직접 정해야 해서임
- `serve`와 `run`은 `answer.yaml`을 AI 쪽으로 보내지 않음. 서버는 `load_public`만 쓰고, `run`은 공개 부분만 임시 폴더에 옮겨 담음
- 채점은 `score.py`의 규칙 코드만 함. 실행이 실패한 시도를 정답, 오답과 섞지 않음
- `cases/`의 증거는 실제 엔진에서 일으킨 것만 넣음. 손으로 고치거나 지어내지 않고 `reproduce.py`를 다시 돌림
- 증거가 없는 사례는 README의 「바로 돌릴 수 있는 사례」에 넣지 않음(`tests/test_case.py`가 확인함)
- `record`는 읽기만 함. 비밀번호는 환경 변수로 받고 명령줄 인자와 설정 파일에 두지 않음
- 하위 프로세스는 셸 없이 인자 목록으로 띄우고 `process.py`로 정리함
- `claude`, `codex`의 옵션을 바꾸거나 버전을 올리면 가짜 API 서버를 띄워 실제 바이너리가 보내는 도구 목록과 지시 글을 다시 확인함
- CI는 실제 모델을 부르지 않음. 가짜 AI(`tests/fake_ai.py`)로 확인함
- 검증 순서: `uv run ruff format --check` → `uv run ruff check` → `uv run mypy` → `uv run pytest` → `uv run incident-check validate cases --allow-pending`
- 이슈와 PR은 개조식으로 씀. 커밋과 PR에 이슈 번호를 넣음
