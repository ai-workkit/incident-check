"""`e2e/compose.yaml`로 띄운 Postgres, Kafka, Flink, Iceberg에서 사례를 일으키고 `record` 수집기로 읽음."""

import json
import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path

from _common import collected, collector

E2E = Path(__file__).resolve().parents[1] / "e2e"
KAFKA = "127.0.0.1:19092"
FLINK = "http://127.0.0.1:8081"
PG_ADMIN = "host=127.0.0.1 port=15432 dbname=postgres user=postgres"
os.environ |= {
    # S3Mock이 범위 요청의 응답에도 파일 전체의 체크섬을 붙여 pyarrow가 거절함. 재현 환경에서만 끔
    "AWS_RESPONSE_CHECKSUM_VALIDATION": "when_required",
    "PYICEBERG_CATALOG__LAKE__TYPE": "rest",
    "PYICEBERG_CATALOG__LAKE__URI": "http://127.0.0.1:8181",
    "PYICEBERG_CATALOG__LAKE__S3__ENDPOINT": "http://127.0.0.1:9090",
    "PYICEBERG_CATALOG__LAKE__S3__ACCESS_KEY_ID": "test",
    "PYICEBERG_CATALOG__LAKE__S3__SECRET_ACCESS_KEY": "test",
    "PYICEBERG_CATALOG__LAKE__S3__REGION": "us-east-1",
    "INCIDENT_CHECK_REPRODUCE_DSN": "host=127.0.0.1 port=15432 dbname=postgres user=observer",
}


def wait(what: str, condition, seconds: int = 120):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if value := condition():
            return value
        time.sleep(1)
    raise SystemExit(f"{seconds}초 안에 끝나지 않음: {what}")


def compose(*arguments: str, timeout: int = 180) -> str:
    done = subprocess.run(
        ["docker", "compose", *arguments], cwd=E2E, capture_output=True, text=True, timeout=timeout
    )
    if done.returncode:
        raise SystemExit(f"docker compose {arguments[0]} 실패\n{done.stderr[-3000:]}")
    return done.stdout


def rest(path: str, body: dict | None = None, method: str | None = None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(FLINK + path, data, {"Content-Type": "application/json"}, method=method)
    with urllib.request.urlopen(request, timeout=30) as response:
        raw = response.read()
    return json.loads(raw) if raw else None


def sql(name: str, topic: str, columns: str, statements: str, savepoint: str | None = None) -> str:
    """Kafka 토픽을 `source` 표로 두고 SQL을 제출해 마지막 작업 번호를 냄."""
    text = f"SET 'pipeline.name'='{name}';\n"
    if savepoint:
        text += f"SET 'execution.state-recovery.path'='{savepoint}';\n"
    text += f"""CREATE CATALOG lake WITH ('type'='iceberg', 'catalog-type'='rest', 'uri'='http://catalog:8181',
  'io-impl'='org.apache.iceberg.aws.s3.S3FileIO', 's3.endpoint'='http://s3:9090', 's3.path-style-access'='true');
CREATE TEMPORARY TABLE source ({columns}) WITH ('connector'='kafka', 'topic'='{topic}',
  'properties.bootstrap.servers'='kafka:9092', 'properties.group.id'='{topic}-loader',
  'scan.startup.mode'='earliest-offset', 'format'='json');
CREATE DATABASE IF NOT EXISTS lake.shop;
{statements}
"""
    (E2E / ".work" / "sql" / f"{name}.sql").write_text(text)
    output = compose("exec", "-T", "jobmanager", "bin/sql-client.sh", "-f", f"/sql/{name}.sql")
    jobs = re.findall(r"Job ID: ([0-9a-f]{32})", output)
    if "[ERROR]" in output or not jobs:
        raise SystemExit(f"{name} 제출 실패\n{output[-3000:]}")
    return jobs[-1]


def topic(name: str, **config: str) -> None:
    from confluent_kafka.admin import AdminClient, NewTopic

    admin = AdminClient({"bootstrap.servers": KAFKA})
    admin.create_topics([NewTopic(name, 1, 1, config=config)])[name].result(30)


def publish(name: str, values: list[dict]) -> None:
    from confluent_kafka import Producer

    producer = Producer({"bootstrap.servers": KAFKA})
    for value in values:
        producer.produce(name, json.dumps(value).encode(), partition=0)
    if producer.flush(30):
        raise SystemExit("Kafka에 다 쓰지 못함")


def rows(table: str) -> list[dict]:
    from pyiceberg.catalog import load_catalog
    from pyiceberg.exceptions import NoSuchTableError

    try:
        found = load_catalog("lake").load_table(f"shop.{table}")
    except NoSuchTableError:
        return []
    return found.scan().to_arrow().to_pylist()


def savepoint(job: str) -> str:
    trigger = rest(f"/jobs/{job}/savepoints", {"cancel-job": False})["request-id"]
    result = wait(
        "savepoint",
        lambda: (s := rest(f"/jobs/{job}/savepoints/{trigger}"))["status"]["id"] == "COMPLETED" and s,
    )
    return result["operation"]["location"]


def cancel(job: str) -> None:
    rest(f"/jobs/{job}", method="PATCH")
    wait("작업 중지", lambda: rest(f"/jobs/{job}")["state"] == "CANCELED")


def observe(**sources) -> dict[str, str]:
    """`record` 수집기로 읽어 파일 이름별 글을 돌려줌."""
    found = collector()
    for name, config in sources.items():
        if name == "postgres":
            found.postgres(config, False)
        else:
            getattr(found, name)(config)
    return {name: text for (name, _, _), text in zip(found.items, collected(found), strict=True)}


def service_log(service: str, pattern: str, tail: int = 60) -> str:
    lines = compose("logs", "--no-color", "--no-log-prefix", service).splitlines()
    found = [line for line in lines if re.search(pattern, line)]
    if not found:
        raise SystemExit(f"{service} 로그에 기대한 줄이 없음: {pattern}")
    return "\n".join(line[:1000] for line in found[-tail:]) + "\n"
