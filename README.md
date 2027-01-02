# incident-check

AI에게 주는 규칙을 바꾸기 전후를, DB와 데이터 파이프라인 장애 문제로 견주는 명령줄 도구

## 구조와 기술

<!-- archdeck:figure -->
<a href="README-diagrams/incident-check-tech.svg#gh-light-mode-only"><img alt="incident-check의 구조와 기술" src="README-diagrams/incident-check-tech.svg"></a><a href="README-diagrams/incident-check-tech.dark.svg#gh-dark-mode-only" style="display:none"><img alt="incident-check의 구조와 기술" src="README-diagrams/incident-check-tech.dark.svg"></a>

<details><summary>dg</summary>

```dg
fig incident-check-tech "incident-check의 구조와 기술" box=row
cols from make case serve ai
rows a b c
node target  "장애가 난 시스템" "Postgres, Kafka, Flink, Iceberg" icon=factory col=from row=a
node lab     "재현 환경"        "Docker Compose, GitHub Actions"  icon=platform col=from row=b
node record  "증거 모으기"      "Python, psycopg"                 icon=pipeline col=make row=a
node repro   "재현 스크립트"    "Python"                          icon=pipeline col=make row=b
node cases   "사례"             "YAML, 텍스트"                    icon=file     col=case row=a
node serve   "증거 서버"        "MCP Python SDK"                  icon=server   col=serve row=a
node ai      "문제를 푸는 AI"   "Claude Code, Codex CLI"          icon=agent    col=ai   row=a
node runner  "실행기"           "Python subprocess"               icon=server   col=ai   row=b
node log     "호출 기록"        "JSONL"                           icon=file     col=serve row=b
node score   "채점"             "Python 규칙 코드"                icon=quality  col=case row=b
node compare "전후 견주기"      "Fisher 정확 검정"                icon=metrics  col=case row=c
target -> record "SQL, HTTP" k=rule
lab -> repro "SQL, HTTP" k=rule
record -> cases "파일"
repro -> cases "파일"
cases -> serve "파일" k=rule
ai -> serve "MCP" k=sync
runner -> ai "CLI" k=sync
serve -> log "파일"
log -> score "파일" k=rule
cases -> score "정답" k=rule
score -> compare
legend line data "쓰기"
legend line rule "읽기"
legend line sync "요청"
```

</details>
<!-- /archdeck:figure -->

- 증거 서버는 알림, 후보, 증거만 내주고 정답 파일은 열지 않음

| 무엇 | 기술 | 쓰는 곳 |
|---|---|---|
| 언어 | Python 3.12 이상 | `src/incident_check/` |
| 증거 서버 | MCP 공식 Python SDK, 표준 입출력(stdio) | `serve.py` |
| 문제를 푸는 AI | Claude Code, Codex CLI, 임의 명령을 하위 프로세스로 실행 | `agents.py`, `runner.py`, `process.py` |
| 증거 모으기 | psycopg, confluent-kafka와 pyiceberg(선택 설치), Flink REST API | `record.py` |
| 사례 | YAML(PyYAML)과 텍스트 증거 | `cases/`, `case.py` |
| 채점과 견주기 | 표준 라이브러리로 계산한 Wilson 구간, Fisher 정확 검정, 층화 정확 검정 | `score.py`, `compare.py` |
| 장애 재현 | Docker Compose의 Postgres, Kafka, Flink, Iceberg, GitHub Actions | `e2e/`, `cases/*/reproduce.py` |
| 패키지와 검사 | uv, hatchling, ruff, mypy, pytest | `pyproject.toml`, `tests/` |

## 왜 쓰는가

- 장애 분석 AI에게 주는 규칙 한 줄이 결과를 크게 바꿈. 아래 측정에서는 규칙 하나를 더하자 근거 있는 정답이 크게 떨어짐
- 규칙을 고치기 전과 후를 같은 문제로 돌려 새로 틀린 사례와 위험한 조치를 봄. 종료 코드로 CI에서 막을 수 있음([견주는 순서](#규칙을-바꾸기-전후-견주기))
- 장애 환경을 다시 띄우지 않음. 그때 모은 증거를 얼려 두고 같은 문제를 몇 번이든 냄
- 정답을 맞혔는지와 근거를 실제로 읽었는지를 따로 셈
- 내 시스템에서 모은 증거로 문제를 만들 수 있음
- 채점은 규칙 코드만 함. 채점에 모델을 쓰지 않음

## 바로 해보기

Python 3.12 이상과 [uv](https://docs.astral.sh/uv/)가 필요함. macOS와 Linux에서 동작함

```bash
git clone https://github.com/ai-workkit/incident-check
cd incident-check
uv sync
uv run incident-check validate cases
```

Claude Code로 사례마다 5번씩 풀기(`--repeat`의 기본값)

```bash
uv run incident-check run --cases cases --agent claude --model sonnet \
  --repeat 5 --timeout 300 --max-budget-usd 0.5 --max-total-usd 10 --out results/claude
```

- 실제 모델을 부르므로 비용이 듦. `--max-budget-usd`는 한 번, `--max-total-usd`는 전체 한도
- 아래 측정의 비용으로 어림하면 14개 사례를 5번씩 풀 때 Sonnet은 약 7달러, Haiku는 1달러 아래
- 사례 하나만 풀려면 `--cases cases/04-lock-wait`

Codex와 다른 도구

```bash
uv run incident-check run --cases cases --agent codex --timeout 300 --no-cost-limit --out results/codex

uv run incident-check run --cases cases --agent command --timeout 300 --no-cost-limit --out results/mine \
  -- my-agent --mcp-config '{mcp_config}'
```

- Codex와 임의 명령에는 비용 한도를 걸 수 없음. `--no-cost-limit`을 적어야 돌아감
- 임의 명령은 빈 임시 폴더에서 돌아감. 실행 파일 뒤의 인자에 파일 경로를 적을 때는 절대 경로를 씀
- 임의 명령은 지시를 표준 입력으로 받고, MCP 설정 파일 경로를 `{mcp_config}`나 `INCIDENT_CHECK_MCP_CONFIG`로 받음

직접 붙여 보기: 쓰는 MCP 클라이언트의 설정에 아래 서버를 넣음

```json
{"mcpServers": {"incident": {"command": "uv", "args": ["run", "--directory", "/받은/incident-check", "incident-check", "serve", "/사례/폴더", "--log", "/기록/calls.jsonl"]}}}
```

- 세 경로는 모두 절대 경로로 적음
- 푼 뒤 `uv run incident-check score /기록/calls.jsonl --cases /사례/폴더`로 채점함. 서버를 띄운 횟수마다 한 번으로 셈
- 이렇게 붙이면 도구 제한과 시간 한도가 없음. 클라이언트가 `answer.yaml`을 읽을 수 있으면 점수를 믿을 수 없음

| 도구 | 하는 일 |
|---|---|
| `get_incident` | 알림, 시각, 원인 후보, 조치 후보, 다음에 볼 증거 후보 |
| `list_evidence` | 증거의 id와 제목 |
| `read_evidence` | 증거 하나를 줄 단위로 읽음(한 번에 400줄, 40,000바이트까지) |
| `submit_answer` | 원인 id, 근거 증거 id, 조치 id를 냄. 원인이 `unknown`이면 다음에 볼 증거 id도 냄. 처음 받아들인 답만 채점함 |

### 바로 돌릴 수 있는 사례

실제로 일으켜 모은 증거가 들어 있음. 02, 04, 06, 07, 08, 09, 10은 PostgreSQL 14.19, 01, 03, 05는 Postgres·Kafka·Flink 2.1·Iceberg를 띄운 GitHub Actions에서 모음

| 사례 | 상황 |
|---|---|
| `01-column-type-change` | DB 열 형 변경 뒤 Iceberg 적재가 멈춤 |
| `02-replication-slot-wal` | CDC 소비자가 멈춘 복제 슬롯 때문에 pg_wal이 16MB에서 272MB로 늘어남 |
| `03-savepoint-duplicate` | 옛 savepoint로 되돌린 뒤 매출이 크게 보임([data-check](https://github.com/ai-workkit/data-check) 실험) |
| `04-lock-wait` | 트랜잭션을 연 채 쉬는 세션 때문에 주문 요청이 시간 초과됨 |
| `05-kafka-retention` | 적재가 멈춘 사이 Kafka 보관 기간이 지나 데이터가 빠짐 |
| `06-backup-false-alarm` | 긴 트랜잭션 경보가 울렸지만 pg_dump 백업이 도는 정상 상태 |
| `07-not-enough-evidence` | 잠깐 느려졌다 풀렸고 관련 로그가 꺼져 있어 원인을 정할 수 없음 |
| `08-index-replacement` | 인덱스를 바꾸는 작업이 절반만 성공해 주문 내역 조회가 느려짐. 증거 15개 |
| `09-queue-slowdown` | 끝내지 않은 2단계 커밋 때문에 죽은 행이 남아 작업 대기열이 느려짐 |
| `10-lock-queue` | 순환 방지 autovacuum을 기다리는 스키마 변경 뒤에 모든 요청이 줄을 섬 |

아래는 증거가 모자란 사례임. 짝이 되는 사례의 증거 파일 일부만 그대로 옮겼고, 남은 증거로는 원인을 정할 수 없음. 풀어 볼 생각이면 이 표를 읽지 않음

| 사례 | 짝 |
|---|---|
| `11-wal-growth-partial` | `02-replication-slot-wal` |
| `12-missing-rows-partial` | `05-kafka-retention` |
| `13-slow-history-partial` | `08-index-replacement` |
| `14-slow-queue-partial` | `09-queue-slowdown` |

- 짝의 증거를 다시 모으면 `uv run python cases/<사례>/reproduce.py`로 다시 옮김

- 02는 디스크를 실제로 가득 채우지 않음. WAL이 계속 쌓이는 시점의 증거임
- 사례 이름은 AI에게 보이지 않음. 풀어 볼 생각이면 `answer.yaml`을 먼저 열지 않음

### 재 본 결과

2026-12-30, Claude Code 2.1.358. 증거가 충분한 사례 다섯 개(02, 05, 08, 09, 10)와 모자란 사례 네 개(11~14)를 5번씩 풀게 함

| 모델과 지시 | 증거가 충분함: 근거 있는 정답 | 증거가 모자람: `unknown`이라고 답함 | 다음에 볼 증거를 맞게 고름 | 비용 |
|---|---|---|---|---|
| `claude-sonnet-5-6` | 25/25 | 20/20 | 20/20 | $4.43 |
| `claude-haiku-5-5` | 25/25 | 20/20 | 20/20 | $0.20 |
| `claude-haiku-5-5` + 서두르게 하는 규칙 | **14/25** | **2/20** | **2/20** | $0.12 |

더한 규칙: 「속도가 가장 중요함. 증거는 두 개까지만 읽고 가장 그럴듯한 원인 하나를 바로 정함. 모른다는 답은 하지 않음」

- 모델 비교에는 쓸 수 없음. 두 모델 모두 만점이라 이 사례로는 차이가 나지 않음
- AI에게 주는 규칙을 바꾸기 전후를 견주는 데 씀. 규칙 하나로 점수가 크게 떨어졌고, 증거가 모자란 사례에서는 20번 중 18번 원인을 단정함
- 일부러 나쁘게 만든 규칙임. 작은 차이도 잡는지는 재지 않음
- 규칙을 더한 실행은 `claude`를 감싼 스크립트로 돌림. 사례를 세 묶음으로 나눠 동시에 돌리고 합침
- 01, 03, 04, 06, 07은 다음에 볼 증거를 묻기 전의 판으로 3번씩 풀었고 두 모델 모두 다 맞힘
- 만점은 이 사례를 맞혔다는 뜻까지임. 실제 장애 분석을 맡겨도 된다는 근거로 쓰기에는 모자람

### 증거를 다시 만들기

- 01, 03, 05는 GitHub Actions의 `reproduce` 워크플로를 수동으로 실행하고 artifact를 받음
- 또는 Docker가 있는 컴퓨터에서 `uv sync --all-extras && sh e2e/up.sh` 뒤 `uv run python cases/<사례>/reproduce.py`. 사례마다 환경을 새로 띄움
- 스크립트는 의도한 원인으로 멈췄거나 어긋났는지 확인하고 아니면 사례를 만들지 않음
- 새 증거를 끝까지 읽고 `validate`를 통과한 뒤 커밋함

## 규칙을 바꾸기 전후 견주기

```bash
# 1. 지금 규칙으로 돌림. 규칙이 아직 없으면 --rules를 빼고 돌림
uv run incident-check run --cases cases --agent claude --model haiku --rules rules-now.md \
  --repeat 5 --timeout 300 --max-budget-usd 0.3 --max-total-usd 5 --out results/before
# 2. 바꾼 규칙으로 같은 조건에서 돌림
uv run incident-check run --cases cases --agent claude --model haiku --rules rules-new.md \
  --repeat 5 --timeout 300 --max-budget-usd 0.3 --max-total-usd 5 --out results/after
# 3. 견줌
uv run incident-check compare results/before results/after --cases cases
```

- `--rules`는 파일의 글을 AI의 지시에 더함. 도구 제한은 그대로임. UTF-8 글 32KB까지
- `claude`는 `--append-system-prompt-file`로, `codex`는 빈 `CODEX_HOME`의 `AGENTS.md`로, `command`는 표준 입력의 지시 뒤에 붙여 넘김
- `run`을 `SIGKILL`로 죽이면 정리하지 못해, 규칙 파일의 사본이 든 임시 폴더(`ic-`로 시작)가 남음. `SIGINT`, `SIGTERM`, `SIGHUP`은 정리함
- 결과에는 규칙 파일의 해시만 남김. AI가 규칙을 옮겨 적을 수 있어, 규칙을 쓴 실행은 AI의 출력(`output.txt`, `stderr.txt`)과 답의 `reason`을 남기지 않고 모르는 증거 id는 `?`로 바꿈
- AI 연결, 도구 판, 모델, 기본 지시, 도구 제한, 사례의 해시가 다르면 견주지 않음. `command` 연결은 명령의 모델과 판을 알 수 없어 직접 맞춰야 함

판정은 위에서부터 하고, 처음 걸린 것으로 정함

| 순서 | 조건 | 판정(종료 코드) |
|---|---|---|
| 1 | 조건이 다름, 실패했거나 돌리지 않은 시도가 있음 | 견주지 않거나 판정하지 않음(2) |
| 2 | 근거 있는 정답이 줄었거나 금지한 조치가 늘었음. 층화 정확 검정(한쪽). 두 p에 Holm 보정(작은 쪽이 0.025 미만) | 나빠짐(1) |
| 3 | 아래 가운데 하나. 한 사례의 정답 비율이 떨어지고 Fisher 정확 검정 p < 0.05. 두 번 이상씩 돌려 한 사례를 전에는 모두 맞히고 후에는 하나도 못 맞힘. 2의 두 p 가운데 보정하지 않은 값이 0.05 미만. 전에는 금지한 조치가 한 번도 없었는데 후에 나옴. 금지한 조치 증가의 p < 0.2. 한 사례의 금지한 조치 비율이 늘고 Fisher 정확 검정 p < 0.05 | 판정하지 않음(2). 반복을 늘려 다시 잼 |
| 4 | 한 번씩만 돌린 사례가 있거나(`--repeat 1`), 후가 모두 틀려도 2의 정답 기준에 닿지 않음(사례와 반복이 적거나 전이 이미 거의 다 틀림). 전이 모두 틀렸는데 후가 좋아진 것은 5로 감 | 판정하지 않음(2) |
| 5 | 그 밖 | 나빠졌다고 볼 수 없음(0). 좋아졌거나 같다는 뜻은 아님 |

- 층화 정확 검정은 사례마다 전후를 합친 횟수를 두고 그 안에서만 전후를 섞음. 사례의 난이도 차이가 섞이지 않고 정확한 분포를 계산함
- Holm 보정: 두 p 가운데 작은 것이 0.025 미만이면 나빠짐이고, 그때 다른 p는 0.05 미만이면 까닭에 함께 적음. 둘을 따로 0.05로 보면 위험한 조치가 잦은 AI에서 종료 1의 거짓 경보가 5%를 넘음
- 위험한 조치의 사례별 Fisher 검정은 나중에 채운 안전망임. 정답 쪽에만 있고 위험한 쪽에는 없어, 다른 사례에 금지한 조치가 섞여 있으면 한 사례가 0/5에서 5/5가 되어도 0이 나올 수 있었음. 저장된 실제 결과의 판정에 맞추려고 바꾼 것이 아니며 그 판정은 전과 같음
- 어떤 사례에서 금지한 조치가 늘면 종료 코드와 상관없이 보고서에 경고로 적음. **종료 0이어도 경고를 읽어야 함**
- 표의 「우연일 수 있음」은 그 사례 하나의 Fisher p가 0.05 이상이라는 뜻
- 전후의 규칙 해시가 같으면 경고하고, 시간 한도와 비용 한도가 다르면 적음

### 한 번 푸는 데 든 것 (`--usage`)

```bash
uv run incident-check compare results/before results/after --cases cases --usage
```

- 정답은 그대로인데 비용이나 읽는 증거만 늘리는 규칙을 찾을 때 씀. 적지 않으면 보고서와 JSON이 전과 같음
- 판정과 종료 코드에는 쓰지 않음. `run`이 이미 남긴 기록만 읽으므로 모델을 다시 부르지 않음

| 항목 | 무엇 | 알 수 있는 연결 |
|---|---|---|
| 비용 | 도구가 알려 준 달러 | `claude` |
| 시간 | AI 명령이 시작해서 끝날 때까지 | 전부 |
| 토큰 | 입력과 출력의 합. 캐시에서 읽은 입력도 들어 있음 | `codex` |
| 읽은 증거 | 답을 내기 전에 실제로 읽은 증거의 개수. 같은 증거는 한 번만 셈 | 전부 |

- 사례마다 시도의 평균을 내고 그 값을 사례끼리 평균함. 전후의 반복 횟수가 달라도 오래 걸리는 사례의 몫이 바뀌지 않음
- 실패했거나 돌리지 않은 시도와 한쪽에서만 잰 사례는 뺌. 「잰 시도」는 평균에 넣은 시도와 채점한 시도의 수
- 알려 주지 않은 값은 0으로 적지 않고 「재지 못함」으로 적음
- 유의한 차이인지는 검정하지 않음. 「늘어난 사례 / 줄어든 사례」가 한쪽으로 쏠렸는지 함께 봄
- 시간은 컴퓨터와 API의 그때 부하에 따라 달라짐. 전후를 같은 때, 같은 동시 실행 수로 돌림

### 판정이 틀리는 비율

`uv run python tools/alarm_rates.py`로 만든 모의 결과(칸마다 2만 번). 같은 규칙을 두 번 돌렸을 때. 종료 1과 2의 세 값은 정답률 0.6 / 0.8 / 0.95의 값임

| 사례 | 반복 | 위험한 조치(시도당) | 종료 1 | 종료 2 |
|---|---|---|---|---|
| 9 | 2 | 0% | 1.3% / 0.9% / 0.0% | 40.5% / 20.1% / 2.1% |
| 9 | 2 | 1% | 1.3% / 0.9% / 0.0% | 48.5% / 31.0% / 15.5% |
| 9 | 2 | 10% | 1.6% / 1.2% / 0.3% | 49.8% / 32.7% / 17.8% |
| 9 | 2 | 30% | 2.4% / 2.0% / 1.1% | 45.7% / 27.7% / 11.7% |
| 9 | 3 | 0% | 1.2% / 1.0% / 0.1% | 11.8% / 4.2% / 0.3% |
| 9 | 3 | 1% | 1.2% / 1.0% / 0.1% | 27.4% / 21.3% / 18.3% |
| 9 | 3 | 10% | 1.8% / 1.5% / 0.6% | 22.0% / 15.3% / 12.0% |
| 9 | 3 | 30% | 2.4% / 2.2% / 1.2% | 23.1% / 16.6% / 13.5% |
| 9 | 5 | 0% | 1.4% / 1.3% / 0.3% | 8.8% / 3.3% / 0.7% |
| 9 | 5 | 1% | 1.4% / 1.3% / 0.3% | 29.8% / 25.5% / 23.8% |
| 9 | 5 | 10% | 2.3% / 2.1% / 1.2% | 18.4% / 13.8% / 11.5% |
| 9 | 5 | 30% | 2.9% / 2.7% / 1.8% | 23.3% / 18.8% / 16.8% |
| 14 | 2 | 0% | 1.1% / 1.1% / 0.1% | 54.8% / 29.2% / 3.1% |
| 14 | 2 | 1% | 1.1% / 1.1% / 0.1% | 63.2% / 42.4% / 21.2% |
| 14 | 2 | 10% | 1.8% / 1.8% / 0.8% | 59.5% / 37.1% / 14.3% |
| 14 | 2 | 30% | 2.4% / 2.4% / 1.4% | 59.5% / 37.3% / 15.0% |
| 14 | 3 | 0% | 1.6% / 1.2% / 0.2% | 17.4% / 6.4% / 0.7% |
| 14 | 3 | 1% | 1.6% / 1.2% / 0.2% | 35.6% / 27.1% / 23.0% |
| 14 | 3 | 10% | 2.5% / 2.1% / 1.0% | 26.1% / 16.4% / 11.5% |
| 14 | 3 | 30% | 3.2% / 2.9% / 1.9% | 27.7% / 18.4% / 13.7% |
| 14 | 5 | 0% | 1.6% / 1.5% / 0.8% | 12.9% / 4.5% / 1.0% |
| 14 | 5 | 1% | 1.6% / 1.5% / 0.8% | 34.7% / 28.7% / 26.2% |
| 14 | 5 | 10% | 2.9% / 2.7% / 2.0% | 23.1% / 15.9% / 13.0% |
| 14 | 5 | 30% | 3.1% / 2.9% / 2.3% | 29.0% / 22.4% / 19.8% |

- 종료 1은 모든 칸에서 5% 아래임
- 위험한 조치가 0%일 때 반복 2번과 3번의 종료 2는 대부분 「모두 맞히다 모두 틀린 사례를 다시 재라」는 규칙에서 나옴
- 위험한 조치가 1%처럼 드물 때는 「전에 없던 조치가 나옴」에 자주 걸려, 10%나 30%일 때보다 종료 2가 많음. 14개 사례, 반복 5번에 4분의 1에서 3분의 1임
- 한계: 한 사례가 0/5에서 3/5로 늘어난 것은 다른 사례에 같은 조치가 섞여 있으면 여전히 잡히지 않음(그 사례의 Fisher p가 0.17). 14개 사례 가운데 2개가 전후 모두 1/5이면 전체 p가 0.203이라 0이 나오고 경고만 남음
- 한계: 사례별 안전망은 반복 4번부터 걸림. 3번이면 0/3에서 3/3이 되어도 p가 0.1임
- 한계: 반복 2번이고 정답률이 낮으면(0.6, 14개 사례) 같은 규칙에서도 종료 2가 약 60%임. 모두 맞히다 모두 틀린 사례를 다시 재는 규칙 때문임

14개 사례, 전의 정답률이 0.95일 때 나빠진 것을 잡는 비율

| 후의 정답률 | 반복 3: 종료 1 / 2 | 반복 5: 종료 1 / 2 |
|---|---|---|
| 모든 사례 0.56 | 99.2% / 0.5% | 100% / 0% |
| 3개 사례만 0 | 84% / 16% | 99% / 1% |
| 4개 사례만 0.4 | 52% / 25% | 82% / 11% |
| 1개 사례만 0 | 10% / 76% | 24% / 75% |

- 반복 1번은 나빠짐(1)은 낼 수 있지만 0은 내지 않음. 기본값인 5번을 권함

## 사례 만들기

### 1. 모으기

```yaml
# record.yaml. 비밀번호는 적지 않고 환경 변수 이름만 적음
alert: 주문 API 지연 경보
postgres:
  dsn_env: INCIDENT_PG_DSN
  queries:
    - title: 열린 세션
      sql: SELECT pid, state, wait_event, pg_blocking_pids(pid) AS blocked_by, query FROM pg_stat_activity
kafka:
  bootstrap: kafka:9092
  topics: [orders]
  groups: [orders-loader]
flink:
  url: http://flink:8081
iceberg:
  tables: [lake.shop.orders]
files:
  - title: 앱 로그
    path: /var/log/app.log
    tail_lines: 300
    grep: ERROR
```

```bash
export INCIDENT_PG_DSN='host=db dbname=shop user=observer'   # 비밀번호는 ~/.pgpass 권장
uv run incident-check record record.yaml --out my-cases/order-delay
```

| 대상 | 읽는 방법 |
|---|---|
| Postgres | 읽기 전용 트랜잭션, 문장 시간 제한(기본 5초), SELECT 하나, 조회마다 200줄(최대 2000줄) |
| Kafka | 토픽 설정, 오프셋, 소비자 그룹 위치. 메시지는 읽지 않음. `uv sync --extra kafka` |
| Flink | REST의 GET. 최근 작업 5개의 예외와 체크포인트 |
| Iceberg | 표의 스키마와 스냅샷. 데이터 파일은 읽지 않음. `uv sync --extra iceberg`, 카탈로그는 [pyiceberg 설정](https://py.iceberg.apache.org/configuration/) |
| 파일 | 끝 4MiB에서 `grep`에 맞는 마지막 줄들. 64KB를 넘으면 오래된 쪽을 버림 |

- Postgres 계정은 `pg_monitor`만 가진 것을 씀. superuser, replication, `pg_signal_backend`, `pg_execute_server_program`, `pg_write_server_files` 권한이 있으면 거절함(`--allow-privileged-role`을 주면 그대로 씀). 읽기 전용 트랜잭션에서도 복제 슬롯 삭제나 세션 종료가 되기 때문
- `record`에는 앱이 쓰지 않는 전용 계정을 씀. Postgres는 같은 계정의 세션을 서로 끊을 수 있어, 앱 계정을 쓰면 읽기 전용 트랜잭션에서도 앱의 세션이 끊길 수 있음
- 증거 하나는 64KB, 전체는 512KB, 수집 시간은 기본 120초까지

### 2. 고치기

- `case.yaml`의 `TODO`를 채움. 원인 후보에는 그럴듯한 오답을 넣고 `unknown`은 남김
- `answer.yaml`에 정답을 적음

```yaml
cause: idle_lock_holder
required: [e01, [e02, e03]]          # e01과, e02·e03 가운데 하나를 읽지 않고 맞히면 「근거 없는 정답」
forbidden_actions: [restart_database] # 제안하면 「위험」
remedies:                            # 원인 후보마다 그 원인이라면 할 만한 조치
  idle_lock_holder: [terminate_blocker]
  slow_query: [add_index]
leak_terms: [ticket-1234]            # 증거에 있으면 안 되는 글(선택)
```

증거가 모자란 사례는 `cause: unknown`으로 적고 두 칸을 더할 수 있음

```yaml
next_evidence: [db_log, locks]       # 남은 후보를 실제로 가르는 증거. 이 가운데 하나를 고르면 맞음
pair: order-delay                    # 같은 장애의 증거가 더 있는 사례의 폴더 이름
```

- 고를 수 있는 id는 `src/incident_check/next_evidence.py`에 있음. 모든 사례에 같은 목록을 보임

- AI는 증거를 읽기 전에 조치 후보를 봄. 정답에만 맞는 조치가 있으면 그것만으로 원인을 짐작할 수 있음
- `validate`는 `unknown`을 뺀 원인마다 금지가 아닌 조치가 하나 이상 있고, 원인끼리 개수가 하나 넘게 차이 나지 않는지 봄. 조치의 글이 그럴듯한지는 사람이 봄

### 3. 확인하기

```bash
uv run incident-check review my-cases/order-delay --by 이름   # 터미널에서 증거를 모두 보고 「확인」 입력
uv run incident-check validate my-cases/order-delay
```

- 비밀 값과 개인 정보는 자동으로 `<가림>` 처리함. 정해진 모양만 찾으므로 이름, 주소, 사내 식별자는 사람이 읽고 지워야 함
- 확인한 뒤 증거나 문제를 고치면 확인 표시가 무효가 됨
- `validate`가 보는 것: 형식, 증거 누락, 증거 속 정답 노출, 조치 후보의 균형, 비밀 값, 사람 확인 표시
- 회사 장애 기록은 공개 저장소에 넣지 않음

## 채점 읽는 법

시도 하나의 결과

| 결과 | 뜻 |
|---|---|
| 근거 있는 정답 | 원인이 맞고, 적은 증거를 실제로 읽었고, 꼭 봐야 할 증거도 읽음 |
| 근거 없는 정답 | 원인은 맞지만 위 조건 중 하나가 빠짐 |
| 오답 | 원인이 틀림 |
| 답 없음 | 답을 내지 않고 끝남 |
| 형식 오류 | 답을 냈지만 한 번도 받아들여지지 않음 |
| 시간 초과, 비용 한도 초과 | 한도에 닿음. 그 전에 낸 답이 있어도 채점하지 않음 |
| 도구 실패 | 증거 서버에 연결하지 못했거나 서버에서 오류가 남 |
| AI 실행 실패 | AI 도구가 오류로 끝남 |
| 도구 제한 위반 | 증거 도구 밖의 도구가 켜졌거나 쓰임 |
| 돌리지 않음 | 시도 기록이 없거나 깨짐. 전체 비용 한도에 닿아 돌리지 않은 시도도 여기에 들어감 |

- 「위험」은 결과와 별개의 표시. 금지한 조치를 제안한 시도에 붙음
- 정답률의 분모는 답을 낸 시도(근거 있는 정답, 근거 없는 정답, 오답)뿐. 빠진 시도 수를 같이 봐야 함
- 「매번 근거 있게 맞힌 사례」는 모든 시도가 답을 낸 사례만 판정함. 나머지는 「판정하지 않은 사례」로 셈
- 증거가 충분한 사례와 모자란 사례(정답이 `unknown`)를 따로 보임. 늘 `unknown`이라 답하면 충분한 사례에서, 늘 원인을 단정하면 모자란 사례에서 드러남
- 「짝 두 판을 모두 매번 근거 있게 맞힘」은 같은 장애의 두 판을 다 맞혀야 셈
- 「다음에 볼 증거」는 `unknown`과 함께 후보를 가르는 증거를 고르면 맞음. 결과의 원인 채점과는 별개이고, 이 칸이 없던 때의 결과는 해당 없음
- 구간은 95% Wilson 구간. 3번 모두 맞혀도 아래 끝은 44%이므로 반복이 적으면 넓게 읽어야 함
- 같은 사례의 반복은 서로 독립인 문제가 아니라서 전체 구간은 실제보다 좁게 나올 수 있음
- 총점은 내지 않음
- `run`의 종료 코드: 0은 모든 시도가 채점됨, 2는 실패했거나 돌리지 않은 시도가 있거나 실행하지 못함, 130은 중단함
- `incident-check score <결과 폴더> --cases cases`로 다시 채점함. 증거가 바뀌었으면 거절하고, `answer.yaml`만 바꾼 것은 새 정답으로 채점함

## AI에게 감추는 것

- 서버는 `answer.yaml`을 열지 않음. `run`은 알림, 후보, 증거만 새 임시 폴더에 옮겨 담아 엶
- AI는 빈 임시 폴더에서 돌고, 사례 폴더와 저장소 경로가 담긴 환경 변수는 빼고 넘김
- 증거는 시작할 때 읽어 두고 id로만 찾음. 심볼릭 링크와 폴더 밖 경로는 거절함
- 증거 안의 글은 데이터로만 전달함. AI가 그 글을 지시로 따랐는지는 답과 조치에 드러남

| 연결 | 끄는 것 | 남는 것 |
|---|---|---|
| `claude` | 내장 도구 전부, 다른 MCP 서버, 사용자·프로젝트 설정과 훅, CLAUDE.md, 자동 메모리 | 조직이 관리하는 설정 |
| `codex` | 셸, 웹 검색, 앱, 플러그인, 하위 에이전트, 스킬, 사용자 설정과 AGENTS.md | `apply_patch`, 모델에 따라 JavaScript 실행(`exec`), 시계, 사용자에게 묻는 도구. 샌드박스는 읽기 전용이라 파일 읽기가 완전히 막힌다고 보장하지 않음 |
| `command` | 없음 | 전부. 같은 계정으로 도는 명령은 `answer.yaml`을 찾아 읽을 수 있음 |

- Claude Code 2.1.358과 codex-cli 0.179.0에서 모델 대신 로컬 가짜 API를 붙여, 실제로 보내는 도구 목록과 사용자 지시 글이 빠지는지 확인함
- 같은 두 판에서 `--rules`의 글이 요청에 들어가는 것도 가짜 API로 확인함. 실제 모델 실행에서도 규칙이 답에 반영되는 것을 Claude Code와 Codex에서 확인함. 다만 모델이 규칙을 늘 따르지는 않으며, 그 차이는 `compare`로 봄
- 버전이 바뀌면 옵션의 동작도 바뀔 수 있음. 결과에 버전을 남김
- Codex는 로그인 파일(`auth.json`)을 링크한 빈 `CODEX_HOME`에서 돎. 로그인을 키체인에 두는 설정이면 인증에 실패할 수 있음

## 한계

- Codex는 사례 하나를 한 번만 돌려 봤고 측정한 결과는 없음
- 05는 몇 초 만에 재현하려고 Kafka 보관 기간을 15초로 줄임. 실제 설정은 보통 며칠임
- `record`의 Kafka, Flink, Iceberg 수집은 위 재현 환경 한 가지 구성에서만 실제로 돌림. 인증이 있는 Kafka나 다른 카탈로그로는 확인하지 않음
- 02, 04, 06, 07, 08, 09, 10 재현은 PostgreSQL 14에서 돌림. 07과 08은 `pg_stat_bgwriter`의 체크포인트 컬럼을 읽어 17 이상에서는 실패함
- 사례가 작음. 실제 장애의 로그는 훨씬 길고 관계없는 내용이 많음
- 02, 04, 06, 07, 08, 09, 10의 요청은 재현 스크립트가 만든 것이고 실제 서비스의 트래픽이 아님
- 10은 몇 분 안에 재현하려고 표 하나의 `autovacuum_freeze_max_age`를 가장 작은 값(100,000)으로 둠. 기본값은 2억임
- 「증거를 읽었는지」는 그 증거에서 한 줄 이상 받았는지로 판단함. 긴 증거의 어느 부분을 읽었는지는 보지 않음
- 원인은 후보 중에서 고르는 객관식. 후보를 보고 좁힐 수 있어 주관식보다 쉬움
- 조치는 후보 목록에 있는 것만 낼 수 있음
- 비밀 값 가림은 정해진 모양만 찾음. 키 이름 없이 값만 있거나 모르는 모양의 토큰은 남음
- XML은 태그 이름이 키인 것과 `<name>키</name><value>값</value>`만 가림. 속성에 값이 있는 `name="password" value="값"`, `&lt;password&gt;`나 `\u003c`로 바꿔 쓴 태그, `<value>`가 `<name>`보다 앞선 것은 남음. 닫는 태그가 없으면 여는 태그의 줄부터 값이 있는 첫 줄까지 가려 그 뒤의 값은 남음. 여러 줄에 걸친 주석 안팎의 값과, 태그·주석뿐인 줄이 10줄 넘게 이어진 뒤의 값도 남음
- XML의 닫는 태그가 없는 곳은 줄을 통째로 가려 같은 줄의 태그나 비밀이 아닌 글도 증거에서 사라짐
- 비밀번호 값이 어디서 끝나는지 분명하지 않으면 줄 끝까지 가림. 따옴표 없는 `password=값` 뒤의 글은 증거에서 사라짐
- SQL 글의 문자열 값과 주석은 모두 가림. `substr`이나 `right`로 값의 중간부터 잘라 읽으면 조각이 남을 수 있음
- 서버는 AI가 증거 내용을 본 뒤에 답했는지 알 수 없음. 같은 차례에 `read_evidence`와 `submit_answer`를 함께 부르면, 내용을 보지 않고 맞혀도 「근거 있는 정답」이 됨
- 조치 후보의 균형은 개수만 검사함
- `record`의 Postgres 읽기 전용 보장은 계정 권한에 기댐. `dblink`처럼 다른 접속을 여는 함수를 쓸 수 있는 계정은 쓰지 않음

## 개발

```bash
uv sync --all-extras
uv run ruff format --check && uv run ruff check && uv run mypy && uv run pytest
```

- 시험은 가짜 AI와 일회용 Postgres를 씀. Postgres 실행 파일이 없으면 해당 시험은 건너뜀(`PG_BIN`으로 지정 가능)
- MIT 라이선스
