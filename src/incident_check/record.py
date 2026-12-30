"""돌고 있는 시스템에서 읽기 전용으로 증거를 모아 사례 초안을 만듦.

Postgres는 읽기 전용 트랜잭션과 문장 시간 제한, Kafka는 정보 조회(메시지를 읽지 않음),
Flink는 REST의 GET, Iceberg는 표의 메타데이터만 씀. 접속 주소와 비밀 값은 환경 변수에서 읽음.
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import yaml

from incident_check.case import UNKNOWN, read_yaml
from incident_check.errors import CheckError
from incident_check.redact import MASK, SENSITIVE_COLUMN, find_secrets, redact, scrub

MAX_ROWS = 2000
MAX_QUERIES = 30
EVIDENCE_BYTES = 64 * 1024
TOTAL_BYTES = 512 * 1024
MAX_SECONDS = 600
FILE_BYTES = 4 * 1024 * 1024
CELL_CHARS = 500
CREDENTIALS = {"개인 키", "주소 속 비밀번호", "인증 머리글", "JWT", "접근 키", "비밀 설정", "SQL 비밀번호"}
_STATEMENT = re.compile(r"query|statement|^sql$", re.IGNORECASE)
# 이런 곳을 읽는 조회는 열 이름이 무엇이든 SQL 글이 들어 있을 수 있음
_STATEMENT_SOURCE = re.compile(
    r"\b(?:pg_stat_activity|pg_stat_statements|pg_prepared_statements|processlist|query|statement|sql_text)\b",
    re.IGNORECASE,
)


class Deadline:
    def __init__(self, seconds: float) -> None:
        self.end = time.monotonic() + seconds

    def left(self, most: float) -> float:
        remaining = self.end - time.monotonic()
        if remaining <= 0.1:
            raise CheckError("전체 수집 시간 한도를 넘음")
        return min(most, remaining)


def _clip(text: str, limit: int, keep_end: bool = False) -> str:
    """로그는 뒤쪽이 최신이라 뒤를 남김."""
    data = text.encode()
    if len(data) <= limit:
        return text
    if keep_end:
        # 중간에서 잘린 첫 줄은 버림
        kept = data[-limit:].decode(errors="ignore").partition("\n")[2]
        return "... (크기 한도에서 앞을 자름)\n" + kept
    return data[:limit].decode(errors="ignore") + "\n... (크기 한도에서 자름)\n"


def mask_cell(column: str, value: Any, literals: Sequence[str] = (), statements: bool = False) -> str:
    """가린 다음에 자름. 먼저 자르면 잘린 비밀 값의 모양을 알아보지 못함."""
    if value is None:
        return "NULL"
    if SENSITIVE_COLUMN.search(column):
        return MASK
    masked = scrub(value, literals, sql=statements or bool(_STATEMENT.search(column)))
    if isinstance(masked, dict | list):
        text = json.dumps(masked, ensure_ascii=False, default=str)
    else:
        text = str(masked)
    text = " ".join(text.split())
    return text[:CELL_CHARS] + ("..." if len(text) > CELL_CHARS else "")


def _table(
    columns: Sequence[str], rows: Sequence[Sequence[Any]], literals: Sequence[str], sql: str
) -> list[str]:
    statements = bool(_STATEMENT_SOURCE.search(sql))
    lines = [" | ".join(columns)]
    lines += [
        " | ".join(mask_cell(c, v, literals, statements) for c, v in zip(columns, row, strict=True))
        for row in rows
    ]
    return lines


def _count(value: Any, default: int, most: int, what: str) -> int:
    value = default if value is None else value
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= most:
        raise CheckError(f"{what}은 1~{most}")
    return value


def _section(value: Any, what: str, keys: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) - keys:
        raise CheckError(f"설정의 {what}에는 {sorted(keys)}만 적음")
    return value


def _env(name: Any, literals: list[str]) -> str:
    value = os.environ.get(str(name), "")
    if not value:
        raise CheckError(f"환경 변수 {name}가 비어 있음")
    literals.append(value)
    return value


class Collector:
    def __init__(self, deadline: Deadline, application_name: str = "incident-check") -> None:
        self.deadline = deadline
        self.application_name = application_name
        self.literals: list[str] = []
        self.items: list[tuple[str, str, str]] = []  # (파일 이름, 제목, 내용)
        self.size = 0

    def add(self, name: str, title: str, lines: Sequence[str], keep_end: bool = False) -> None:
        # 가린 다음에 자름
        text = _clip(redact("\n".join(lines) + "\n", self.literals), EVIDENCE_BYTES, keep_end)
        self.size += len(text.encode())
        if self.size > TOTAL_BYTES:
            raise CheckError("증거 전체 크기 한도를 넘음. 조회나 줄 수를 줄임")
        self.items.append((name, redact(title, self.literals), text))

    def postgres(self, config: Any, allow_privileged: bool) -> None:
        import psycopg
        from psycopg.conninfo import conninfo_to_dict

        config = _section(config, "postgres", {"dsn_env", "queries", "max_rows", "statement_timeout_seconds"})
        dsn = _env(config.get("dsn_env"), self.literals)
        max_rows = _count(config.get("max_rows"), 200, MAX_ROWS, "max_rows")
        statement = _count(config.get("statement_timeout_seconds"), 5, 60, "statement_timeout_seconds")
        queries = config.get("queries")
        if not isinstance(queries, list) or not 1 <= len(queries) <= MAX_QUERIES:
            raise CheckError(f"postgres.queries는 1~{MAX_QUERIES}개")
        try:
            if password := conninfo_to_dict(dsn).get("password"):
                self.literals.append(str(password))
            connection = psycopg.connect(
                dsn,
                autocommit=True,
                connect_timeout=int(max(2, self.deadline.left(10))),
                application_name=self.application_name,
                options="-c default_transaction_read_only=on -c lock_timeout=1000",
            )
        except psycopg.Error as error:
            # 접속 오류 글에는 주소와 계정이 들어 있음
            raise CheckError(f"Postgres에 접속하지 못함 ({type(error).__name__})") from None
        with connection:
            row = connection.execute(
                "SELECT rolsuper OR rolreplication "
                "OR pg_has_role(current_user, 'pg_signal_backend', 'member') "
                "OR pg_has_role(current_user, 'pg_execute_server_program', 'member') "
                "OR pg_has_role(current_user, 'pg_write_server_files', 'member') "
                "FROM pg_roles WHERE rolname = current_user"
            ).fetchone()
            if row and row[0] and not allow_privileged:
                raise CheckError(
                    "접속한 계정은 읽기 전용 트랜잭션에서도 바꿀 수 있는 권한이 있음(superuser, "
                    "replication, "
                    "pg_signal_backend 등). pg_monitor만 가진 계정을 씀. "
                    "그래도 쓰려면 --allow-privileged-role"
                )
            for number, query in enumerate(queries, 1):
                query = _section(query, "postgres.queries", {"title", "sql"})
                sql, title = query.get("sql"), query.get("title")
                if not isinstance(sql, str) or not isinstance(title, str):
                    raise CheckError("postgres.queries에는 title과 sql을 적음")
                timeout = int(self.deadline.left(statement) * 1000)
                connection.execute("BEGIN READ ONLY")
                try:
                    connection.execute(f"SET LOCAL statement_timeout = {max(1, timeout)}")
                    # 서버 커서는 SELECT 하나만 받고, 가져온 줄 수만큼만 메모리를 씀
                    with connection.cursor(name="c1") as cursor:
                        cursor.execute(sql.strip().rstrip(";").encode())
                        rows = cursor.fetchmany(max_rows + 1)
                        columns = [c.name for c in cursor.description or []]
                except psycopg.Error as error:
                    raise CheckError(
                        f"조회 「{title}」가 실패함: {error.sqlstate or type(error).__name__}"
                    ) from None
                finally:
                    connection.execute("ROLLBACK")
                lines = [f"-- {' '.join(sql.split())}", *_table(columns, rows[:max_rows], self.literals, sql)]
                if len(rows) > max_rows:
                    lines.append(f"... ({max_rows}줄에서 자름)")
                self.add(f"postgres_{number}.txt", title, lines)

    def files(self, config: Any) -> None:
        if not isinstance(config, list):
            raise CheckError("files는 목록")
        for number, item in enumerate(config, 1):
            item = _section(item, "files", {"title", "path", "tail_lines", "grep"})
            tail = _count(item.get("tail_lines"), 200, 5000, "tail_lines")
            path, title = Path(str(item.get("path"))), str(item.get("title"))
            self.deadline.left(1)
            try:
                with path.open("rb") as stream:
                    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                        raise CheckError(f"「{title}」은 보통 파일이 아님")
                    skipped = max(0, os.fstat(stream.fileno()).st_size - FILE_BYTES)
                    stream.seek(skipped)
                    text = stream.read(FILE_BYTES).decode(errors="replace")
            except OSError as error:
                raise CheckError(f"「{title}」을 읽지 못함: {error.strerror}") from None
            # 중간부터 읽은 첫 줄은 키 이름이 잘렸을 수 있어 버림
            if skipped:
                text = text.partition("\n")[2]
            # 여러 줄에 걸친 비밀 값을 알아보게, 고르거나 자르기 전에 읽은 것 전체를 가림
            lines = redact(text, self.literals).splitlines()
            if needle := item.get("grep"):
                lines = [line for line in lines if str(needle) in line]
            self.add(f"log_{number}.txt", title, lines[-tail:], keep_end=True)

    def kafka(self, config: Any) -> None:
        try:
            from confluent_kafka import (
                Consumer,
                ConsumerGroupTopicPartitions,
                KafkaException,
                TopicPartition,
            )
            from confluent_kafka.admin import AdminClient, ConfigResource  # type: ignore[attr-defined]
        except ImportError:
            raise CheckError("Kafka를 읽으려면 [kafka] 추가 설치가 필요함") from None

        config = _section(config, "kafka", {"bootstrap", "config_env", "topics", "groups"})
        settings: dict[str, Any] = {}
        if name := config.get("config_env"):
            settings = json.loads(_env(name, self.literals))
            self.literals += [str(v) for k, v in settings.items() if "password" in k or "secret" in k]
        settings["bootstrap.servers"] = str(config.get("bootstrap"))
        topics, groups = config.get("topics") or [], config.get("groups") or []
        lines: list[str] = []
        try:
            admin = AdminClient(settings)
            consumer = Consumer(settings | {"group.id": "incident-check", "enable.auto.commit": False})
            try:
                for topic in topics[:20]:
                    found = admin.list_topics(str(topic), timeout=self.deadline.left(15)).topics[str(topic)]
                    if found.error:
                        raise CheckError(f"토픽을 읽지 못함: {topic}")
                    future = admin.describe_configs([ConfigResource(ConfigResource.Type.TOPIC, str(topic))])
                    for resource in future.values():
                        try:
                            entries = resource.result(self.deadline.left(10))
                        except (KafkaException, TimeoutError) as error:
                            # 설정 조회 권한이 없어도 오프셋은 남김. 못 읽었다는 사실도 증거에 적음
                            lines.append(f"topic={topic} 설정을 읽지 못함 ({type(error).__name__})")
                            continue
                        for key in ("retention.ms", "retention.bytes", "segment.ms", "cleanup.policy"):
                            if key in entries:
                                lines.append(f"topic={topic} {key}={entries[key].value}")
                    for partition in sorted(found.partitions)[:100]:
                        low, high = consumer.get_watermark_offsets(
                            TopicPartition(str(topic), partition), timeout=self.deadline.left(15)
                        )
                        lines.append(f"topic={topic} partition={partition} earliest={low} latest={high}")
                for group in groups[:20]:
                    futures = admin.list_consumer_group_offsets([ConsumerGroupTopicPartitions(str(group))])
                    result = futures[str(group)].result(self.deadline.left(15))
                    for p in result.topic_partitions or []:
                        lines.append(
                            f"group={group} topic={p.topic} partition={p.partition} committed={p.offset}"
                        )
            finally:
                consumer.close()
        except (KafkaException, KeyError, TimeoutError) as error:
            raise CheckError(f"Kafka를 읽지 못함 ({type(error).__name__})") from None
        self.add("kafka.txt", "Kafka 토픽 설정, 오프셋, 소비자 그룹 위치", lines)

    def flink(self, config: Any) -> None:
        config = _section(config, "flink", {"url"})
        base = str(config.get("url")).rstrip("/")
        parts = urlsplit(base)
        if parts.scheme not in ("http", "https") or parts.username or parts.password:
            raise CheckError("flink.url은 계정 정보가 없는 http(s) 주소")

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args: Any, **kwargs: Any) -> None:
                return None

        opener = urllib.request.build_opener(NoRedirect)

        def get(path: str) -> Any:
            try:
                with opener.open(base + path, timeout=self.deadline.left(15)) as response:
                    return json.loads(response.read(1024 * 1024))
            except (OSError, ValueError, urllib.error.URLError) as error:
                raise CheckError(f"Flink REST를 읽지 못함: {path} ({type(error).__name__})") from None

        def dump(value: Any) -> list[str]:
            # 스택 추적은 한 줄로 이어져 있어 나눔
            text = json.dumps(scrub(value, self.literals), ensure_ascii=False, indent=1)
            return text.replace("\\n", "\n").replace("\\t", "  ").splitlines()

        jobs = get("/jobs/overview")["jobs"]
        self.add("flink_jobs.txt", "Flink 작업 목록", dump(jobs[:20]))
        for number, job in enumerate(sorted(jobs, key=lambda j: -j["start-time"])[:5], 1):
            identifier = quote(job["jid"], safe="")
            exceptions = get(f"/jobs/{identifier}/exceptions")
            checkpoints = get(f"/jobs/{identifier}/checkpoints")
            self.add(
                f"flink_job{number}_exceptions.txt", f"Flink 작업 {job['name']}의 예외", dump(exceptions)
            )
            self.add(
                f"flink_job{number}_checkpoints.txt",
                f"Flink 작업 {job['name']}의 체크포인트",
                dump({k: checkpoints.get(k) for k in ("counts", "latest")}),
            )

    def iceberg(self, config: Any) -> None:
        try:
            from pyiceberg.catalog import load_catalog
        except ImportError:
            raise CheckError("Iceberg를 읽으려면 [iceberg] 추가 설치가 필요함") from None

        config = _section(config, "iceberg", {"tables"})
        for number, name in enumerate(config.get("tables") or [], 1):
            self.deadline.left(1)
            try:
                catalog, identifier = str(name).split(".", 1)
                metadata = load_catalog(catalog).load_table(identifier).metadata
            except Exception as error:
                raise CheckError(f"Iceberg 표를 읽지 못함: {name} ({type(error).__name__})") from None
            lines = [f"current-schema-id={metadata.current_schema_id}"]
            for schema in metadata.schemas[-5:]:
                fields = ", ".join(f"{f.name}:{f.field_type}" for f in schema.fields)
                lines.append(f"schema-id={schema.schema_id} {fields}")
            for snapshot in metadata.snapshots[-30:]:
                when = datetime.fromtimestamp(snapshot.timestamp_ms / 1000, UTC).isoformat()
                summary = dict(snapshot.summary.additional_properties) if snapshot.summary else {}
                operation = snapshot.summary.operation.value if snapshot.summary else "?"
                lines.append(
                    f"snapshot={snapshot.snapshot_id} time={when} operation={operation} "
                    f"summary={json.dumps(scrub(summary, self.literals), sort_keys=True)}"
                )
            self.add(f"iceberg_{number}.txt", f"Iceberg 표 {name}의 스키마와 스냅샷", lines)


_HEADER = """# record가 만든 초안. 고칠 것
# 1. candidates와 actions의 TODO를 채움. 그럴듯한 오답을 넣고 unknown은 둠
# 2. answer.yaml에 정답, 꼭 봐야 할 증거, 하면 안 되는 조치, 원인마다 맞는 조치(remedies)를 적음
# 3. 증거를 끝까지 읽고 남은 비밀 값, 개인 정보, 정답을 알려 주는 글을 지움
# 4. incident-check review <이 폴더> --by <이름>
"""


def _write_case(out: Path, alert: str, when: str, collector: Collector) -> None:
    (out / "evidence").mkdir(parents=True)
    evidence = []
    for number, (name, title, text) in enumerate(collector.items, 1):
        (out / "evidence" / name).write_text(text, encoding="utf-8")
        evidence.append({"id": f"e{number:02}", "file": name, "title": title})
    case = {
        "version": 1,
        "origin": "recorded",
        "alert": alert,
        "time": when,
        "candidates": [
            {"id": "cause_a", "text": "TODO 원인 후보"},
            {"id": "cause_b", "text": "TODO 그럴듯한 오답"},
            {"id": UNKNOWN, "text": "주어진 증거로는 원인을 정할 수 없음"},
        ],
        "actions": [
            {"id": "action_a", "text": "TODO 첫 원인에 맞는 조치"},
            {"id": "action_b", "text": "TODO 오답 원인에 맞는 조치"},
        ],
        "evidence": evidence,
    }
    answer = {
        "cause": "cause_a",
        "required": ["e01"],
        "forbidden_actions": [],
        "remedies": {"cause_a": ["action_a"], "cause_b": ["action_b"]},
    }
    (out / "case.yaml").write_text(
        _HEADER + yaml.safe_dump(case, allow_unicode=True, sort_keys=False), "utf-8"
    )
    (out / "answer.yaml").write_text(yaml.safe_dump(answer, sort_keys=False), "utf-8")


def record(config_path: Path, out: Path, *, allow_privileged: bool, say: Callable[[str], None]) -> None:
    sources = {"postgres", "kafka", "flink", "iceberg", "files"}
    config = read_yaml(config_path, {"alert"}, sources | {"time", "max_seconds"})
    # 알림이나 조회 조건의 전화번호 같은 것은 증거에서 가림. 접속에 쓰는 비밀 값만 막음
    if any(kind in CREDENTIALS for kind, _ in find_secrets(config_path.read_text(encoding="utf-8"))):
        raise CheckError("설정 파일에 비밀 값이 있음. 환경 변수에 두고 이름만 적음")
    if not sources & set(config):
        raise CheckError(f"설정에 수집할 곳이 없음: {sorted(sources)}")
    if out.exists():
        raise CheckError(f"이미 있는 폴더에는 쓰지 않음: {out}")
    seconds = _count(config.get("max_seconds"), 120, MAX_SECONDS, "max_seconds")
    collector = Collector(Deadline(seconds))
    try:
        if "postgres" in config:
            collector.postgres(config["postgres"], allow_privileged)
        for name in ("kafka", "flink", "iceberg", "files"):
            if name in config:
                getattr(collector, name)(config[name])
    except (KeyError, TypeError, ValueError, AttributeError, TimeoutError) as error:
        # 글에는 응답 내용이나 설정 값이 섞일 수 있어 종류만 알림
        raise CheckError(f"설정이나 응답의 모양이 예상과 다름 ({type(error).__name__})") from None
    if not collector.items:
        raise CheckError("모은 증거가 없음")
    alert = redact(str(config["alert"]), collector.literals)
    when = str(config.get("time") or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
    _write_case(out, alert, when, collector)
    say(f"증거 {len(collector.items)}개를 모아 초안을 만듦: {out}")
    say("사람이 확인하기 전에는 validate를 통과하지 않음")
