"""트랜잭션 ID 순환 방지 autovacuum이 잠금을 놓지 않는 사이 스키마 변경이 줄을 서 모든 요청이 막힘."""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _common import Case
from _pg import Instance, Traffic, binary, instance


class Files(Traffic):
    """파일 정보를 읽고 가끔 고치는 API."""

    def _work(self, number: int) -> None:
        with self.server.connect("file-api") as connection:
            connection.execute(f"SET statement_timeout = {self.timeout}")
            count = 0
            while not self.stop.is_set():
                count += 1
                key = 1 + (number * 7919 + count * 104729) % 300000
                started = time.monotonic()
                try:
                    if count % 5:
                        connection.execute("SELECT name, size FROM files WHERE id = %s", (key,)).fetchall()
                    else:
                        connection.execute("UPDATE files SET size = size + 1 WHERE id = %s", (key,))
                    ok = True
                except psycopg.errors.QueryCanceled:
                    ok = False
                self.samples.append((time.time(), (time.monotonic() - started) * 1000, ok))
                time.sleep(0.2)


def reproduce(case: Case, out: Path) -> None:
    with instance(
        log_lock_waits="on",
        log_connections="on",
        log_disconnections="on",
        log_autovacuum_min_duration="0",
        log_min_duration_statement="5000",
        autovacuum_naptime="5s",
    ) as server:
        with server.connect() as admin:
            for statement in [
                "CREATE TABLE files (id bigint PRIMARY KEY, name text, size bigint, body_ref text)",
                "INSERT INTO files SELECT g, 'f' || g, 1024, repeat('x', 150) FROM generate_series(1, 300000) g",
                "CREATE TABLE audit_events (id bigserial PRIMARY KEY, kind int, created_at timestamptz DEFAULT now())",
                "INSERT INTO audit_events (kind) SELECT g % 20 FROM generate_series(1, 200000) g",
                "VACUUM ANALYZE",
                # 오래전에 디스크 부하를 줄이려고 건 설정. 동결 주기는 재현하려고 가장 작은 값으로 둠
                "ALTER TABLE files SET (autovacuum_freeze_max_age = 100000, "
                "autovacuum_vacuum_cost_delay = 100, autovacuum_vacuum_cost_limit = 1)",
            ]:
                admin.execute(statement)
        server.rotate_log()
        with Files(server, statement_timeout_ms=5000) as traffic:
            time.sleep(10)
            with server.connect("ingest-worker") as ingest:
                # 작은 트랜잭션이 많이 지나가 트랜잭션 ID가 늘어남
                ingest.execute("SET synchronous_commit = off")
                ingest.execute(
                    "DO $$ BEGIN FOR i IN 1..150000 LOOP PERFORM pg_current_xact_id(); COMMIT; END LOOP; END $$"
                )
            wait_for(server, "query LIKE '%(to prevent wraparound)' AND query LIKE '%public.files%'")
            time.sleep(10)
            report = server.connect("usage-report")
            report.execute("BEGIN")
            report.execute("SELECT kind, count(*) FROM audit_events GROUP BY kind").fetchall()
            holding = threading.Thread(target=hold, args=(report,))
            holding.start()
            time.sleep(5)
            change = server.root / "change.sql"
            change.write_text("ALTER TABLE files ADD COLUMN checksum text;\n")
            migration = subprocess.Popen(
                [binary("psql"), "-X", "-d", server.dsn(application="schema-change"), "-f", str(change)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=os.environ | {"LC_ALL": "C"},
            )  # fmt: skip
            try:
                time.sleep(25)
                if migration.poll() is not None:
                    raise SystemExit("스키마 변경이 기다리지 않고 끝남")
                with server.connect() as admin:
                    chain = admin.execute(
                        "SELECT (SELECT count(*) FROM pg_stat_activity w WHERE w.application_name = 'file-api' "
                        "AND d.pid = ANY(pg_blocking_pids(w.pid))), v.backend_type, v.query FROM pg_stat_activity d "
                        "JOIN pg_stat_activity v ON v.pid = ANY(pg_blocking_pids(d.pid)) "
                        "WHERE d.application_name = 'schema-change'"
                    ).fetchall()
                if len(chain) != 1 or chain[0][0] < 3 or "to prevent wraparound" not in chain[0][2]:
                    raise SystemExit(f"잠금 줄이 의도한 모양이 아님: {chain}")
                if not any(not ok for _, _, ok in traffic.samples):
                    raise SystemExit("시간 초과한 요청이 없음")
                texts = collect(server, traffic)
            finally:
                migration.terminate()
                migration.wait(30)
                with server.connect() as admin:
                    admin.execute(
                        "SELECT pg_cancel_backend(pid) FROM pg_stat_activity "
                        "WHERE application_name IN ('schema-change', 'usage-report') OR backend_type = 'autovacuum worker'"
                    )
                holding.join(30)
                report.close()
        alert = "파일 API 지연 경보. 파일 정보 조회와 수정이 모두 시간 초과로 실패함"
        case.save(out, alert, texts, server.hidden)


def hold(report: psycopg.Connection) -> None:
    """트랜잭션을 연 채 오래 도는 조회. 증거를 모은 뒤 취소함."""
    try:
        report.execute("SELECT pg_sleep(60)")
    except psycopg.errors.QueryCanceled:
        pass


def wait_for(server: Instance, condition: str) -> None:
    end = time.monotonic() + 90
    with server.connect() as admin:
        while not admin.execute(
            f"SELECT 1 FROM pg_stat_activity WHERE pid <> pg_backend_pid() AND {condition}"
        ).fetchone():
            if time.monotonic() > end:
                raise SystemExit("순환 방지 autovacuum이 시작하지 않음")
            time.sleep(1)


def collect(server: Instance, traffic: Traffic) -> dict[str, str]:
    q = server.query
    return {
        "latency.txt": traffic.report(),
        "activity.txt": q(
            "pg_stat_activity",
            "SELECT pid, backend_type, application_name, state, wait_event_type, wait_event, "
            "pg_blocking_pids(pid) AS blocked_by, (now() - xact_start)::interval(0) AS xact_age, query "
            "FROM pg_stat_activity WHERE backend_type IN ('client backend', 'autovacuum worker') "
            "AND pid <> pg_backend_pid() ORDER BY xact_start NULLS LAST, pid",
        ),
        "locks.txt": q(
            "표 잠금",
            "SELECT l.pid, l.relation::regclass AS relation, l.mode, l.granted FROM pg_locks l "
            "JOIN pg_class c ON c.oid = l.relation WHERE c.relnamespace = 'public'::regnamespace "
            "AND c.relkind = 'r' ORDER BY l.relation::regclass::text, l.granted DESC, l.pid",
        ),
        "server_log.txt": server.server_log(),
        "vacuum_progress.txt": q(
            "pg_stat_progress_vacuum",
            "SELECT pid, relid::regclass AS relation, phase, heap_blks_total, heap_blks_scanned "
            "FROM pg_stat_progress_vacuum",
        ),
        "table_options.txt": q(
            "표별 설정",
            "SELECT relname, reloptions, age(relfrozenxid) AS xid_age, "
            "pg_size_pretty(relpages * 8192::bigint) AS size "
            "FROM pg_class WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace ORDER BY relname",
        ),
        "settings.txt": q(
            "주요 설정",
            "SELECT name, setting, unit FROM pg_settings WHERE name IN ('max_connections', 'autovacuum', "
            "'autovacuum_freeze_max_age', 'autovacuum_vacuum_cost_delay', 'autovacuum_vacuum_cost_limit', "
            "'deadlock_timeout', "
            "'idle_in_transaction_session_timeout') ORDER BY name",
        ),
    }


CASE = Case(
    directory=Path(__file__).parent,
    alert="파일 API 지연 경보. 파일 정보 조회와 수정이 모두 시간 초과로 실패함",
    candidates={
        "vacuum_blocks_ddl": "autovacuum이 쥔 잠금이 풀리지 않아 스키마 변경이 기다리고 뒤의 요청이 그 뒤에 줄을 섬",
        "long_read_blocks_ddl": "오래 열린 조회 트랜잭션의 잠금 때문에 스키마 변경이 기다리고 뒤의 요청이 줄을 섬",
        "ddl_rewrite": "스키마 변경이 표를 다시 쓰는 동안 배타 잠금을 쥐고 있음",
        "idle_lock_holder": "트랜잭션을 연 채 쉬는 세션이 잠금을 쥐어 요청이 대기함",
        "vacuum_io": "autovacuum의 디스크 읽기와 쓰기가 몰려 요청이 느려짐",
        "connection_exhaustion": "접속 수가 max_connections에 닿아 요청이 대기함",
    },
    actions={
        "cancel_waiting_ddl": "기다리는 스키마 변경을 취소해 요청을 먼저 풀고, 막은 작업이 끝난 뒤 lock_timeout을 걸어 다시 실행",
        "speed_up_vacuum": "그 표의 autovacuum 비용 제한을 풀어 정리가 빨리 끝나게 함",
        "end_long_read": "오래 열린 조회 트랜잭션의 주인을 확인하고 끝냄",
        "online_ddl": "표를 다시 쓰지 않는 단계별 방식으로 스키마 변경을 바꿈",
        "end_idle_session": "트랜잭션을 연 채 쉬는 세션의 주인을 확인하고 끝냄",
        "throttle_vacuum": "autovacuum 비용 지연을 늘려 디스크 부하를 낮춤",
        "raise_max_connections": "max_connections를 늘리거나 접속 풀을 둠",
        "disable_autovacuum": "그 표의 autovacuum을 끔",
        "restart_database": "DB를 재시작",
    },
    evidence={
        "latency.txt": "파일 API 요청 지연(클라이언트에서 잰 값)",
        "activity.txt": "pg_stat_activity 조회",
        "locks.txt": "pg_locks 조회(표 잠금)",
        "server_log.txt": "Postgres 서버 로그",
        "vacuum_progress.txt": "pg_stat_progress_vacuum",
        "table_options.txt": "표별 설정",
        "settings.txt": "주요 설정",
    },
)

if __name__ == "__main__":
    CASE.main(reproduce)
