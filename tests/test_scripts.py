"""사례의 재현 스크립트. 실제 Kafka, Flink 없이 확인할 수 있는 부분."""

import importlib.util
import os
import sys
import threading
import time
from pathlib import Path

import psycopg
import pytest

CASES = Path(__file__).resolve().parents[1] / "cases"
sys.path.insert(0, str(CASES))


def script(name):
    spec = importlib.util.spec_from_file_location(f"case_{name}", next(CASES.glob(f"{name}-*/reproduce.py")))
    module = importlib.util.module_from_spec(spec)
    saved = dict(os.environ)  # _stack이 접속 설정을 환경 변수에 넣음
    try:
        spec.loader.exec_module(module)
    finally:
        os.environ.clear()
        os.environ.update(saved)
    return module


@pytest.fixture(scope="module")
def server():
    import _pg

    try:
        _pg.binary("initdb")
    except SystemExit:
        pytest.skip("Postgres 실행 파일이 없음")
    with _pg.instance(log_lock_waits="on", deadlock_timeout="100ms") as found:
        yield found


def test_relay_survives_column_type_change(server):
    relay = script("01").relay
    sent, errors, stop = [], [], threading.Event()
    with server.connect() as admin:
        admin.execute("CREATE TABLE orders (id bigserial PRIMARY KEY, amount integer NOT NULL)")
        thread = threading.Thread(target=relay, args=(server.dsn(), sent.extend, stop, errors))
        thread.start()
        try:
            time.sleep(4)  # psycopg가 같은 문장을 준비해 둘 만큼 반복함
            admin.execute("ALTER TABLE orders ALTER COLUMN amount TYPE numeric(12, 2)")
            admin.execute("INSERT INTO orders (amount) VALUES (10000.50)")
        finally:
            stop.set()
            thread.join(30)
    assert errors == [] and sent == [{"id": 1, "amount": "10000.50"}]


def test_relay_reports_its_failure(server):
    errors: list[BaseException] = []
    script("01").relay("host=/nonexistent", print, threading.Event(), errors)
    assert isinstance(errors[0], psycopg.OperationalError)


def test_case_01_needs_the_intended_failure():
    verify = script("01").verify
    verify(100, 200, "Caused by: java.io.IOException: Failed to deserialize JSON")
    for arguments in ((200, 200, "Failed to deserialize"), (100, 100, "Failed to deserialize"),
                      (100, 200, "Connection refused")):  # fmt: skip
        with pytest.raises(SystemExit):
            verify(*arguments)


def test_case_03_needs_rewind_duplicates():
    verify = script("03").verify
    rows = [{"id": i} for i in [*range(1, 221), *range(101, 201)]]
    point = "file:/state/savepoints/savepoint-abc"
    verify(rows, 220, f'"restored": "{point}"', point)
    for arguments in (
        (rows, 320, point, point),  # 발행 앱이 두 번 보냄
        ([{"id": i} for i in [*range(1, 221), *range(1, 101)]], 220, point, point),
        (rows, 220, "restored: null", point),
    ):
        with pytest.raises(SystemExit):
            verify(*arguments)


def test_case_05_needs_retention_gap():
    verify = script("05").verify
    verify(list(range(101, 201)), 200)
    for arguments in (([], 200), (list(range(150, 201)), 200), (list(range(101, 201)), 0)):
        with pytest.raises(SystemExit):
            verify(*arguments)


def test_server_log_keeps_whole_entries(server):
    with server.connect() as first, server.connect() as second:
        first.execute("CREATE TABLE stock (n int)")
        first.execute("INSERT INTO stock VALUES (1)")
        with first.transaction():
            first.execute("UPDATE stock SET n = 2")
            waiter = threading.Thread(target=second.execute, args=("UPDATE stock SET n = 3",))
            waiter.start()
            time.sleep(0.6)
        waiter.join(10)
    log = server.server_log()
    assert "still waiting for ShareLock" in log and "DETAIL:" in log and "STATEMENT:" in log


def test_collected_evidence_does_not_name_the_tool(server):
    import _pg

    text = server.query("열린 세션", _pg.ACTIVITY)
    with server.connect() as admin:
        admin.execute("SELECT 1")
    everything = text + server.query("세션 이름", "SELECT application_name, query FROM pg_stat_activity")
    assert "incident" not in everything.lower()


@pytest.mark.parametrize("name", ["02", "04", "06", "07"])
def test_shipped_evidence_is_clean(name):
    folder = next(CASES.glob(f"{name}-*"))
    everything = "".join(p.read_text() for p in (folder / "evidence").iterdir())
    assert "incident" not in everything.lower() and "pg_ls_waldir() |" not in everything
    assert "\nCHECKPOINT" not in everything and "| CHECKPOINT" not in everything


def test_shipped_lock_case_keeps_the_waiting_lines():
    log = next(CASES.glob("04-*/evidence/server_log.txt")).read_text()
    assert "still waiting for ShareLock" in log
