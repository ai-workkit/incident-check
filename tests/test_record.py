"""실제 Postgres로 record를 시험함. Postgres 실행 파일이 없으면 건너뜀."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml
from conftest import ROOT

from incident_check.cli import main
from incident_check.errors import CheckError
from incident_check.record import record
from incident_check.validate import validate

sys.path.insert(0, str(ROOT / "cases"))
import _pg


@pytest.fixture(scope="module")
def server():
    try:
        _pg.binary("initdb")
    except SystemExit:
        pytest.skip("Postgres 실행 파일이 없음")
    with _pg.instance() as found:
        with found.connect() as admin:
            admin.execute("CREATE TABLE customers (id int, email text, full_name text, note text)")
            admin.execute("INSERT INTO customers VALUES (1, 'kim@example.com', '김철수', '010-1234-5678')")
            admin.execute("CREATE TABLE audit (id int)")
            admin.execute("GRANT SELECT, INSERT ON customers TO observer")
            admin.execute(
                "CREATE FUNCTION write_audit() RETURNS int LANGUAGE sql AS "
                "'INSERT INTO audit VALUES (1) RETURNING id'"
            )
        yield found


def config(tmp_path, monkeypatch, server, sql, user="observer", **extra):
    monkeypatch.setenv("TEST_DSN", server.dsn(user) + " password=topsecretpw")
    path = tmp_path / "record.yaml"
    value = {
        "alert": "알림 010-9999-8888",
        "postgres": {"dsn_env": "TEST_DSN", "queries": [{"title": "조회", "sql": sql}], **extra},
    }
    path.write_text(yaml.safe_dump(value, allow_unicode=True))
    return path


def count(server, table="customers"):
    with server.connect() as admin:
        return admin.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_draft_is_redacted_and_needs_review(tmp_path, monkeypatch, server):
    log = tmp_path / "app.log"
    log.write_text("old\nfailed: password=topsecretpw from 10.0.0.9\n")
    path = config(tmp_path, monkeypatch, server, "SELECT * FROM customers")
    value = yaml.safe_load(path.read_text()) | {
        "files": [{"title": "앱 로그", "path": str(log), "tail_lines": 1}]
    }
    path.write_text(yaml.safe_dump(value, allow_unicode=True))
    out = tmp_path / "case"
    record(path, out, allow_privileged=False, say=lambda t: None)
    everything = "".join(p.read_text() for p in out.rglob("*") if p.is_file())
    for secret in ("kim@example.com", "김철수", "010-1234-5678", "010-9999-8888", "topsecretpw", "10.0.0.9"):
        assert secret not in everything
    assert "old" not in (out / "evidence" / "log_1.txt").read_text()
    report = validate(out)
    assert any("TODO" in p for p in report.problems)
    # 사람이 채워도 확인 표시가 없으면 실패
    case = (out / "case.yaml").read_text().replace("TODO ", "")
    (out / "case.yaml").write_text(case)
    assert any("사람 확인" in p for p in validate(out).problems)
    assert main(["review", str(out)]) == 2  # 터미널이 아니면 거절


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO customers VALUES (2)",
        "SELECT 1; COMMIT; INSERT INTO customers VALUES (2)",
        "SELECT 1; SET default_transaction_read_only = off; INSERT INTO customers VALUES (2)",
        "WITH x AS (INSERT INTO customers VALUES (2) RETURNING *) SELECT * FROM x",
        "SELECT write_audit()",
    ],
)
def test_record_cannot_write(tmp_path, monkeypatch, server, sql):
    with pytest.raises(CheckError, match="실패함"):
        record(config(tmp_path, monkeypatch, server, sql), tmp_path / "o", allow_privileged=False, say=str)
    assert count(server) == 1 and count(server, "audit") == 0
    assert not (tmp_path / "o").exists()


def test_limits(tmp_path, monkeypatch, server):
    slow = config(tmp_path, monkeypatch, server, "SELECT pg_sleep(30)", statement_timeout_seconds=1)
    with pytest.raises(CheckError, match="57014"):
        record(slow, tmp_path / "a", allow_privileged=False, say=str)
    many = config(tmp_path, monkeypatch, server, "SELECT g FROM generate_series(1, 100000) g", max_rows=3)
    record(many, tmp_path / "b", allow_privileged=False, say=lambda t: None)
    assert "3줄에서 자름" in (tmp_path / "b" / "evidence" / "postgres_1.txt").read_text()


def test_privileged_role_is_refused(tmp_path, monkeypatch, server):
    path = config(tmp_path, monkeypatch, server, "SELECT 1", user="postgres")
    with pytest.raises(CheckError, match="allow-privileged-role"):
        record(path, tmp_path / "o", allow_privileged=False, say=str)


def test_connection_error_hides_dsn(tmp_path, monkeypatch, server):
    path = config(tmp_path, monkeypatch, server, "SELECT 1", user="nobody_here")
    with pytest.raises(CheckError) as error:
        record(path, tmp_path / "o", allow_privileged=False, say=str)
    assert "topsecretpw" not in str(error.value) and "nobody_here" not in str(error.value)


def test_password_in_config_is_rejected(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text("alert: x\nflink: {url: 'http://admin:pw1234@flink:8081'}\n")
    with pytest.raises(CheckError, match="비밀 값"):
        record(path, tmp_path / "o", allow_privileged=False, say=str)


def test_flink_is_read_with_get_only(tmp_path):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            body = {"jobs": [{"jid": "j1", "name": "load", "start-time": 1}]}
            if self.path.endswith("exceptions"):
                body = {"root-exception": "boom\n\tat A.b"}
            if self.path.endswith("checkpoints"):
                body = {"counts": {"failed": 1}, "latest": {}}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *args):
            pass

    web = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    try:
        path = tmp_path / "c.yaml"
        path.write_text(f"alert: x\nflink: {{url: 'http://127.0.0.1:{web.server_port}'}}\n")
        record(path, tmp_path / "o", allow_privileged=False, say=lambda t: None)
    finally:
        web.shutdown()
    assert "  at A.b" in (tmp_path / "o" / "evidence" / "flink_job1_exceptions.txt").read_text()
    assert len(requests) == 3 and os.path.exists(tmp_path / "o" / "answer.yaml")


def test_iceberg_metadata(tmp_path):
    """로컬 SQLite 카탈로그의 실제 표를 읽음. pyiceberg는 설정을 처음 불러올 때 읽어 새 프로세스로 돌림."""
    pa = pytest.importorskip("pyarrow")
    env = os.environ | {
        "PYICEBERG_CATALOG__TEST__TYPE": "sql",
        "PYICEBERG_CATALOG__TEST__URI": f"sqlite:///{tmp_path}/catalog.db",
        "PYICEBERG_CATALOG__TEST__WAREHOUSE": f"file://{tmp_path}/warehouse",
    }
    make = (
        "import pyarrow as pa\nfrom pyiceberg.catalog import load_catalog\n"
        "c = load_catalog('test'); c.create_namespace('shop')\n"
        "data = pa.table({'id': [1, 2]})\nt = c.create_table('shop.orders', data.schema); t.append(data)\n"
    )
    subprocess.run([sys.executable, "-c", make], env=env, check=True)
    path = tmp_path / "c.yaml"
    path.write_text("alert: x\niceberg: {tables: [test.shop.orders]}\n")
    out = tmp_path / "o"
    subprocess.run(
        [sys.executable, "-m", "incident_check.cli", "record", str(path), "--out", str(out)],
        env=env,
        check=True,
    )
    text = (out / "evidence" / "iceberg_1.txt").read_text()
    assert "operation=append" in text and "id:long" in text and pa


def test_kafka_offsets(tmp_path):
    """librdkafka의 mock 브로커로 봄. mock은 설정 조회를 지원하지 않아, 못 읽은 사실이 남는 것까지 확인함."""
    kafka = pytest.importorskip("confluent_kafka")
    holder = kafka.Producer({"test.mock.num.brokers": 1})
    brokers = holder.list_topics(timeout=10).brokers.values()
    address = ",".join(f"{b.host}:{b.port}" for b in brokers)
    holder.produce("orders", b"x", partition=0)
    holder.flush(10)
    path = tmp_path / "c.yaml"
    path.write_text(f"alert: x\nkafka: {{bootstrap: '{address}', topics: [orders]}}\n")
    record(path, tmp_path / "o", allow_privileged=False, say=lambda t: None)
    text = (tmp_path / "o" / "evidence" / "kafka.txt").read_text()
    assert "partition=0 earliest=0 latest=1" in text and "설정을 읽지 못함" in text
