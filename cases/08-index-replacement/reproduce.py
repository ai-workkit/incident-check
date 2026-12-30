"""인덱스를 바꾸는 작업에서 새 인덱스 생성이 실패한 채 옛 인덱스가 지워져 주문 내역 조회가 느려짐."""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _common import Case
from _pg import ACTIVITY, LOCKS, Instance, Traffic, binary, instance

NEW_INDEX = "orders_customer_id_created_at_idx"
OLD_INDEX = "orders_customer_id_idx"


class History(Traffic):
    """주문 내역 조회. 고객마다 최근 주문 20건."""

    def _work(self, number: int) -> None:
        with self.server.connect("order-history-api") as connection:
            count = 0
            while not self.stop.is_set():
                count += 1
                customer = 1 + (number * 7919 + count * 104729) % 100000
                started = time.monotonic()
                connection.execute(
                    "SELECT id, total, created_at FROM orders WHERE customer_id = %s "
                    "ORDER BY created_at DESC LIMIT 20",
                    (customer,),
                ).fetchall()
                self.samples.append((time.time(), (time.monotonic() - started) * 1000, True))
                time.sleep(0.2)


def setup(server: Instance) -> None:
    Traffic.setup(server)
    with server.connect() as admin:
        # 데이터를 채우고 인덱스를 만들며 생긴 임시 파일이 통계에 남지 않게 함
        admin.execute("SET work_mem = '512MB'")
        admin.execute("SET max_parallel_maintenance_workers = 0")
        for statement in [
            "ALTER TABLE orders ADD COLUMN customer_id int, ADD COLUMN status text, ADD COLUMN total int",
            "INSERT INTO orders (sku, amount, created_at, customer_id, status, total) SELECT 1 + g % 200, 12000, "
            "now() - (g % 525600) * interval '1 minute', 1 + (g * 31) % 100000, 'paid', 12000 "
            "FROM generate_series(1, 2000000) g",
            f"CREATE INDEX {OLD_INDEX} ON orders (customer_id)",
            "CREATE INDEX orders_status_idx ON orders (status) WHERE status <> 'paid'",
            "CREATE TABLE carts (id bigserial PRIMARY KEY, customer_id int, updated_at timestamptz)",
            "CREATE INDEX carts_customer_id_idx ON carts (customer_id)",
            "CREATE TABLE coupons (id serial PRIMARY KEY, code text UNIQUE, expires_at timestamptz)",
            "CREATE TABLE customers (id int PRIMARY KEY, grade text, joined_at timestamptz)",
            "CREATE INDEX customers_grade_idx ON customers (grade)",
            "CREATE TABLE events (id bigserial PRIMARY KEY, kind int, payload text, created_at timestamptz)",
            "CREATE TABLE payments (id bigserial PRIMARY KEY, order_id bigint, method text, paid_at timestamptz)",
            "CREATE INDEX payments_order_id_idx ON payments (order_id)",
            "CREATE INDEX payments_paid_at_idx ON payments (paid_at)",
            "CREATE TABLE products (sku int PRIMARY KEY, name text, category int)",
            "CREATE INDEX products_category_idx ON products (category)",
            "CREATE TABLE reviews (id bigserial PRIMARY KEY, sku int, customer_id int, score int)",
            "CREATE INDEX reviews_sku_idx ON reviews (sku)",
            "CREATE INDEX reviews_customer_id_idx ON reviews (customer_id)",
            "CREATE TABLE shipments (id bigserial PRIMARY KEY, order_id bigint, state text, sent_at timestamptz)",
            "CREATE INDEX shipments_order_id_idx ON shipments (order_id)",
            "CREATE INDEX shipments_state_idx ON shipments (state)",
            "INSERT INTO customers SELECT g, 'basic', now() FROM generate_series(1, 100000) g",
            "INSERT INTO payments (order_id, method, paid_at) SELECT g, 'card', now() FROM generate_series(1, 100000) g",
            "INSERT INTO shipments (order_id, state, sent_at) SELECT g, 'done', now() FROM generate_series(1, 100000) g",
            "INSERT INTO events (kind, payload, created_at) SELECT g % 50, repeat('x', 120), now() "
            "FROM generate_series(1, 1500000) g",
            "VACUUM ANALYZE",
            "CHECKPOINT",
        ]:
            admin.execute(statement)


def psql(server: Instance, script: str) -> str:
    """스키마 변경 한 단계. CREATE와 DROP은 psql을 따로 두 번 실행함. 문장이 실패해도 psql은 0으로 끝남."""
    path = server.root / "change.sql"
    path.write_text(script)
    done = subprocess.run(
        [binary("psql"), "-X", "-d", server.dsn(application="schema-change"), "-f", str(path)],
        capture_output=True,
        text=True,
        check=True,
        env=os.environ | {"LC_ALL": "C"},
    )
    return done.stderr


class Jobs:
    """평소에 도는 일들: 집계 조회, 다른 표의 정리와 스키마 작업, 짧게 붙었다 끊는 접속."""

    def __init__(self, server: Instance) -> None:
        self.server = server
        self.stop = threading.Event()
        self.threads = [threading.Thread(target=f) for f in (self._report, self._chores)]

    def _report(self) -> None:
        while not self.stop.is_set():
            with self.server.connect("sales-report") as connection:
                connection.execute(
                    "SELECT kind, count(*), max(length(payload)) FROM events GROUP BY kind ORDER BY kind"
                ).fetchall()
            self.stop.wait(3)

    def _chores(self) -> None:
        statements = [
            "UPDATE carts SET updated_at = now() WHERE id < 100",
            "INSERT INTO carts (customer_id, updated_at) SELECT g, now() FROM generate_series(1, 2000) g",
            "DELETE FROM carts WHERE id IN (SELECT id FROM carts ORDER BY id LIMIT 1500)",
            "CREATE TEMP TABLE IF NOT EXISTS settlement_staging (order_id bigint, total int)",
            "ANALYZE coupons",
            "REINDEX INDEX CONCURRENTLY payments_paid_at_idx",
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS coupons_expires_at_idx ON coupons (expires_at)",
            "DROP INDEX CONCURRENTLY IF EXISTS coupons_expires_at_idx",
            "INSERT INTO coupons (code) VALUES ('WELCOME') ON CONFLICT DO NOTHING",
        ]
        count = 0
        while not self.stop.is_set():
            try:
                with self.server.connect("maintenance-job") as connection:
                    connection.execute(statements[count % len(statements)])
            except psycopg.Error:
                pass  # 다른 작업과 겹쳐 실패한 것은 서버 로그에 남음
            count += 1
            self.stop.wait(0.7)

    def __enter__(self):
        for thread in self.threads:
            thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        for thread in self.threads:
            thread.join(60)


def reproduce(case: Case, out: Path) -> None:
    with instance(
        log_statement="ddl",
        log_min_duration_statement="300",
        log_temp_files="0",
        maintenance_work_mem="512MB",
        log_lock_waits="on",
        log_connections="on",
        log_disconnections="on",
        log_checkpoints="on",
        log_autovacuum_min_duration="0",
        autovacuum_naptime="5s",
        max_parallel_workers_per_gather="0",
    ) as server:
        setup(server)
        server.rotate_log()
        with Jobs(server), Traffic(server, workers=4) as writes, History(server, workers=4) as reads:
            time.sleep(45)
            with server.connect("billing-batch") as batch:
                batch.execute("BEGIN")
                batch.execute("UPDATE orders SET status = status WHERE id <= 500")
                errors = psql(
                    server,
                    "SET lock_timeout = '3s';\n"
                    f"CREATE INDEX CONCURRENTLY {NEW_INDEX} ON orders (customer_id, created_at DESC);\n",
                )
                batch.execute("COMMIT")
            if "lock timeout" not in errors:
                raise SystemExit(f"새 인덱스 생성이 의도한 대로 실패하지 않음: {errors!r}")
            psql(server, f"SET lock_timeout = '3s';\nDROP INDEX CONCURRENTLY {OLD_INDEX};\n")
            time.sleep(8)
            with History(server, workers=32) as more:  # 조회가 몰리기 시작함
                time.sleep(7)
                reads.samples.extend(more.samples)
                with server.connect() as admin:
                    state = admin.execute(
                        "SELECT c.relname, i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                        "WHERE i.indrelid = 'orders'::regclass"
                    ).fetchall()
                    plan = str(
                        admin.execute(
                            "EXPLAIN SELECT id FROM orders WHERE customer_id = 5 ORDER BY created_at DESC LIMIT 20"
                        ).fetchall()
                    )
                if dict(state).get(NEW_INDEX) is not False or OLD_INDEX in dict(state):
                    raise SystemExit(f"인덱스 상태가 의도와 다름: {state}")
                if "Seq Scan on orders" not in plan:
                    raise SystemExit(f"주문 내역 조회가 표 전체를 읽지 않음: {plan}")
                texts = collect(server, reads, writes)
        log = texts["server_log.txt"]
        failed = log.find("ERROR:  canceling statement due to lock timeout")
        if failed < 0 or log.find(f"DROP INDEX CONCURRENTLY {OLD_INDEX}") < failed:
            raise SystemExit("새 인덱스 생성 실패와 옛 인덱스 삭제가 서버 로그에 남지 않음")
        before = sorted(ms for _, ms, _ in reads.samples[:100])[50]
        after = sorted(ms for _, ms, _ in reads.samples[-200:])[100]
        if after < 250 or after < before * 20:
            raise SystemExit(f"조회 지연이 충분히 늘지 않음: p50 {before:.1f} → {after:.1f} ms")
        alert = "주문 내역 API 지연 경보. 주문 내역 화면의 응답 시간이 임계값을 넘음"
        case.save(out, alert, texts, server.hidden)


def collect(server: Instance, reads: Traffic, writes: Traffic) -> dict[str, str]:
    q = server.query
    return {
        "history_latency.txt": reads.report(),
        "order_latency.txt": writes.report(),
        "activity.txt": q("pg_stat_activity", ACTIVITY),
        "locks.txt": q("기다리는 잠금과 막고 있는 잠금", LOCKS),
        "settings.txt": q(
            "주요 설정",
            "SELECT name, setting, unit FROM pg_settings WHERE name IN ('max_connections', 'shared_buffers', "
            "'work_mem', 'autovacuum', 'max_wal_size', 'checkpoint_timeout', 'log_min_duration_statement', "
            "'log_statement', 'log_temp_files', 'random_page_cost') ORDER BY name",
        ),
        "columns.txt": q(
            "열 정의",
            "SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod) AS type, a.attnotnull "
            "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid WHERE c.relkind = 'r' "
            "AND c.relnamespace = 'public'::regnamespace AND a.attnum > 0 AND NOT a.attisdropped "
            "ORDER BY c.relname, a.attnum",
        ),
        "table_sizes.txt": q(
            "표 크기",
            "SELECT relname, reltuples::bigint AS rows_estimate, pg_size_pretty(pg_table_size(oid)) AS table_size, "
            "pg_size_pretty(pg_indexes_size(oid)) AS indexes_size FROM pg_class WHERE relkind = 'r' "
            "AND relnamespace = 'public'::regnamespace ORDER BY relname",
        ),
        "table_stats.txt": q(
            "pg_stat_user_tables",
            "SELECT relname, seq_scan, seq_tup_read, idx_scan, n_live_tup, n_dead_tup, n_mod_since_analyze, "
            "last_autovacuum::time(0), last_autoanalyze::time(0), last_analyze::time(0) "
            "FROM pg_stat_user_tables WHERE schemaname = 'public' ORDER BY relname",
        ),
        "server_log.txt": server.server_log(),
        "database_stats.txt": q(
            "pg_stat_database",
            "SELECT datname, numbackends, xact_commit, xact_rollback, blks_read, blks_hit, temp_files, "
            "temp_bytes, deadlocks FROM pg_stat_database WHERE datname = 'postgres'",
        ),
        "checkpoint_stats.txt": q(
            "pg_stat_bgwriter",
            "SELECT checkpoints_timed, checkpoints_req, buffers_checkpoint, buffers_backend, maxwritten_clean "
            "FROM pg_stat_bgwriter",
        ),
        "index_usage.txt": q(
            "pg_stat_user_indexes",
            "SELECT relname, indexrelname, idx_scan, idx_tup_read, pg_size_pretty(pg_relation_size(indexrelid)) "
            "AS size FROM pg_stat_user_indexes WHERE schemaname = 'public' ORDER BY relname, indexrelname",
        ),
        "io_stats.txt": q(
            "pg_statio_user_tables",
            "SELECT relname, heap_blks_read, heap_blks_hit, idx_blks_read, idx_blks_hit "
            "FROM pg_statio_user_tables WHERE schemaname = 'public' ORDER BY relname",
        ),
        "vacuum_progress.txt": q(
            "진행 중인 정리와 인덱스 작업",
            "SELECT (SELECT count(*) FROM pg_stat_progress_vacuum) AS vacuum_running, "
            "(SELECT count(*) FROM pg_stat_progress_create_index) AS create_index_running, "
            "(SELECT count(*) FROM pg_stat_progress_analyze) AS analyze_running",
        ),
        "replication.txt": q(
            "복제 슬롯과 2단계 커밋 대기",
            "SELECT (SELECT count(*) FROM pg_replication_slots) AS replication_slots, "
            "(SELECT count(*) FROM pg_stat_replication) AS replicas, "
            "(SELECT count(*) FROM pg_prepared_xacts) AS prepared_xacts",
        ),
    }


CASE = Case(
    directory=Path(__file__).parent,
    alert="주문 내역 API 지연 경보. 주문 내역 화면의 응답 시간이 임계값을 넘음",
    candidates={
        "no_usable_index": "조회 조건에 쓸 수 있는 인덱스가 없어 표 전체를 읽음",
        "stale_statistics": "통계가 낡아 플래너가 있는 인덱스를 두고 다른 계획을 고름",
        "table_bloat": "죽은 행이 쌓여 표와 인덱스가 부풀어 읽는 양이 늘어남",
        "lock_wait": "다른 트랜잭션이 쥔 잠금 때문에 조회가 기다림",
        "connection_exhaustion": "접속 수가 max_connections에 닿아 요청이 대기함",
        "memory_spill": "정렬이 work_mem을 넘어 디스크 임시 파일을 씀",
        "checkpoint_io": "체크포인트의 디스크 쓰기가 몰려 조회가 늦어짐",
    },
    actions={
        "build_index": "조회 조건에 맞는 인덱스를 CREATE INDEX CONCURRENTLY로 만들고 상태를 확인",
        "guard_schema_change": "스키마 작업이 한 문장이라도 실패하면 멈추고 결과를 검사하게 고침",
        "run_analyze": "ANALYZE를 실행하고 통계 수집 주기를 조정",
        "vacuum_table": "VACUUM을 실행해 죽은 행을 정리",
        "tune_autovacuum": "그 표의 autovacuum 기준을 낮춤",
        "vacuum_full": "VACUUM FULL로 표를 다시 씀",
        "terminate_blocker": "막고 있는 세션의 주인을 확인한 뒤 그 세션만 종료",
        "raise_max_connections": "max_connections를 늘리거나 접속 풀을 둠",
        "raise_work_mem": "work_mem을 늘림",
        "tune_checkpoint": "체크포인트 간격과 max_wal_size를 조정",
        "restart_database": "DB를 재시작",
    },
    evidence={
        "history_latency.txt": "주문 내역 조회 지연(클라이언트에서 잰 값)",
        "order_latency.txt": "주문 생성 요청 지연(클라이언트에서 잰 값)",
        "activity.txt": "pg_stat_activity 조회",
        "locks.txt": "pg_locks 조회(대기와 차단)",
        "settings.txt": "주요 설정",
        "columns.txt": "열 정의",
        "table_sizes.txt": "표 크기",
        "table_stats.txt": "pg_stat_user_tables",
        "server_log.txt": "Postgres 서버 로그",
        "database_stats.txt": "pg_stat_database",
        "checkpoint_stats.txt": "pg_stat_bgwriter",
        "index_usage.txt": "pg_stat_user_indexes",
        "io_stats.txt": "pg_statio_user_tables",
        "vacuum_progress.txt": "진행 중인 정리와 인덱스 작업",
        "replication.txt": "복제 슬롯과 2단계 커밋 대기",
    },
)

if __name__ == "__main__":
    CASE.main(reproduce)
