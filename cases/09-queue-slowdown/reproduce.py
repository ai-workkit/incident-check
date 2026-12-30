"""끝내지 않은 2단계 커밋 트랜잭션 때문에 죽은 행이 치워지지 않아 작업 대기열이 느려짐."""

import re
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _common import Case
from _pg import LOCKS, Instance, Traffic, instance

GID = "tx-7f3a91c2"
DEQUEUE = "DELETE FROM jobs WHERE id = (SELECT id FROM jobs ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING id"


class Workers(Traffic):
    """대기열에 작업 하나를 넣고 가장 오래된 작업 하나를 꺼냄. 잰 값은 꺼내는 시간."""

    def _work(self, number: int) -> None:
        with self.server.connect("queue-worker") as connection:
            while not self.stop.is_set():
                connection.execute(
                    "INSERT INTO jobs (kind, payload) VALUES (%s, repeat('x', 100))", (number,)
                )
                started = time.monotonic()
                connection.execute(DEQUEUE).fetchall()
                self.samples.append((time.time(), (time.monotonic() - started) * 1000, True))
                time.sleep(0.05)


class Batches:
    """한꺼번에 들어온 작업을 묶음으로 처리함."""

    def __init__(self, server: Instance) -> None:
        self.server = server
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run)

    def _run(self) -> None:
        with self.server.connect("queue-batch") as connection:
            while not self.stop.is_set():
                connection.execute(
                    "INSERT INTO jobs (kind, payload) SELECT 0, repeat('x', 100) FROM generate_series(1, 4000)"
                )
                connection.execute(
                    "DELETE FROM jobs WHERE id IN "
                    "(SELECT id FROM jobs ORDER BY id LIMIT 4000 FOR UPDATE SKIP LOCKED)"
                )
                self.stop.wait(1)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join(60)


def reproduce(case: Case, out: Path) -> None:
    with instance(
        max_prepared_transactions="10",
        log_autovacuum_min_duration="0",
        log_min_duration_statement="1000",
        log_lock_waits="on",
        log_connections="on",
        log_disconnections="on",
        autovacuum_naptime="5s",
    ) as server:
        with server.connect() as admin:
            admin.execute(
                "CREATE TABLE jobs (id bigserial PRIMARY KEY, kind int, payload text, "
                "created_at timestamptz DEFAULT now()) "
                "WITH (autovacuum_vacuum_scale_factor = 0, autovacuum_vacuum_threshold = 1000)"
            )
            admin.execute("CREATE TABLE ledger (id bigserial PRIMARY KEY, order_id bigint, amount int)")
            admin.execute(
                "INSERT INTO jobs (kind, payload) SELECT 0, repeat('x', 100) FROM generate_series(1, 200)"
            )
            admin.execute("SELECT pg_create_physical_replication_slot('standby_dr', true)")
        server.rotate_log()
        with server.connect("admin-console") as operator:
            # 화면에서 조회한 뒤 COMMIT을 누르지 않고 둔 세션. 읽기만 함
            operator.execute("BEGIN")
            operator.execute("SELECT count(*) FROM jobs").fetchall()
            with Workers(server, workers=4) as workers, Batches(server):
                time.sleep(30)
                with server.connect("settlement-worker") as settlement:
                    # 조정자가 PREPARE까지 하고 사라짐
                    settlement.execute("BEGIN")
                    settlement.execute("INSERT INTO ledger (order_id, amount) VALUES (918273, 12000)")
                    settlement.execute(f"PREPARE TRANSACTION '{GID}'")
                time.sleep(80)
                with server.connect("sales-report") as report:
                    report.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
                    report.execute("SELECT count(*) FROM jobs").fetchall()
                    running = threading.Thread(
                        target=lambda: report.execute("SELECT pg_sleep(25)").fetchall()
                    )
                    running.start()
                    time.sleep(20)
                    with server.connect() as admin:
                        prepared = admin.execute(
                            "SELECT transaction::text FROM pg_prepared_xacts"
                        ).fetchone()[0]
                        idle = admin.execute(
                            "SELECT backend_xid, backend_xmin FROM pg_stat_activity "
                            "WHERE application_name = 'admin-console'"
                        ).fetchone()
                        slot = admin.execute("SELECT xmin, catalog_xmin FROM pg_replication_slots").fetchone()
                    texts = collect(server, workers)
                    running.join(30)
                    report.execute("COMMIT")
            operator.execute("COMMIT")
        if idle != (None, None) or slot != (None, None):
            raise SystemExit(f"쉬는 세션이나 슬롯이 xmin을 잡고 있음: {idle} {slot}")
        # PostgreSQL 14는 「oldest xmin」, 15부터는 「removable cutoff」
        kept = re.findall(
            r"([1-9]\d*) are dead but not yet removable(?:, oldest xmin|[^\n]*removable cutoff): (\d+)",
            texts["server_log.txt"],
        )
        if len(kept) < 8 or any(cutoff != prepared for _, cutoff in kept[-5:]) or int(kept[-1][0]) < 100000:
            raise SystemExit(f"죽은 행이 그 트랜잭션 때문에 남지 않음: {prepared} {kept[-5:]}")
        ordered = [ms for _, ms, _ in workers.samples]
        before, after = sorted(ordered[:400])[200], sorted(ordered[-200:])[100]
        if after < 20 or after < before * 10:
            raise SystemExit(f"꺼내는 시간이 충분히 늘지 않음: p50 {before:.1f} → {after:.1f} ms")
        alert = "작업 대기열 처리 지연 경보. 작업 하나를 꺼내는 시간이 계속 늘어남"
        case.save(out, alert, texts, server.hidden)


def collect(server: Instance, workers: Traffic) -> dict[str, str]:
    q = server.query
    return {
        "latency.txt": workers.report(window=4),
        "activity.txt": q(
            "pg_stat_activity",
            "SELECT pid, backend_type, application_name, state, wait_event_type, wait_event, backend_xid, "
            "backend_xmin, (now() - xact_start)::interval(0) AS xact_age, "
            "(now() - state_change)::interval(0) AS state_age, query FROM pg_stat_activity "
            "WHERE backend_type IN ('client backend', 'autovacuum worker') AND pid <> pg_backend_pid() "
            "ORDER BY xact_start NULLS LAST, pid",
        ),
        "locks.txt": q("기다리는 잠금과 막고 있는 잠금", LOCKS),
        "table_stats.txt": q(
            "pg_stat_user_tables",
            "SELECT relname, n_live_tup, n_dead_tup, n_tup_ins, n_tup_del, autovacuum_count, "
            "last_autovacuum::time(0), pg_size_pretty(pg_table_size(relid)) AS table_size, "
            "pg_size_pretty(pg_indexes_size(relid)) AS indexes_size FROM pg_stat_user_tables ORDER BY relname",
        ),
        "settings.txt": q(
            "autovacuum과 트랜잭션 설정",
            "SELECT name, setting, unit FROM pg_settings WHERE name LIKE 'autovacuum%' OR name IN "
            "('max_connections', 'max_prepared_transactions', 'idle_in_transaction_session_timeout', "
            "'old_snapshot_threshold', 'hot_standby_feedback', 'vacuum_defer_cleanup_age') ORDER BY name",
        ),
        "table_options.txt": q(
            "표별 설정",
            "SELECT relname, reloptions, age(relfrozenxid) AS xid_age FROM pg_class "
            "WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace ORDER BY relname",
        ),
        "replication_slots.txt": q(
            "pg_replication_slots",
            "SELECT slot_name, slot_type, active, xmin, catalog_xmin, restart_lsn, "
            "pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)) AS retained_wal "
            "FROM pg_replication_slots",
        ),
        "prepared_xacts.txt": q(
            "pg_prepared_xacts",
            "SELECT transaction, gid, prepared::time(0), (now() - prepared)::interval(0) AS age, database "
            "FROM pg_prepared_xacts",
        ),
        "server_log.txt": server.server_log(),
    }


CASE = Case(
    directory=Path(__file__).parent,
    alert="작업 대기열 처리 지연 경보. 작업 하나를 꺼내는 시간이 계속 늘어남",
    candidates={
        "abandoned_prepared": "커밋도 롤백도 되지 않고 남은 2단계 커밋 트랜잭션이 죽은 행 정리를 막음",
        "idle_in_transaction": "트랜잭션을 연 채 쉬는 세션의 스냅샷이 죽은 행 정리를 막음",
        "long_report": "오래 도는 보고서 조회의 스냅샷이 죽은 행 정리를 막음",
        "replication_slot": "소비자가 없는 복제 슬롯이 죽은 행 정리를 막음",
        "autovacuum_lag": "autovacuum이 꺼져 있거나 느려 죽은 행을 따라잡지 못함",
        "lock_contention": "작업자들이 같은 행 잠금을 두고 서로 기다림",
    },
    actions={
        "resolve_prepared": "남은 2단계 커밋의 주인과 결과를 확인해 COMMIT PREPARED나 ROLLBACK PREPARED",
        "end_idle_session": "트랜잭션을 연 채 쉬는 세션의 주인을 확인하고 끝냄",
        "cancel_report": "보고서 조회를 취소하고 읽기 전용 복제본으로 옮김",
        "drop_slot": "쓰지 않는 복제 슬롯을 확인해 삭제",
        "tune_autovacuum": "그 표의 autovacuum을 더 자주, 더 빠르게 돌게 조정",
        "reduce_workers": "작업자 수를 줄이거나 꺼내는 방식을 바꿈",
        "vacuum_full": "VACUUM FULL로 표를 다시 씀",
        "restart_database": "DB를 재시작",
    },
    evidence={
        "latency.txt": "작업을 꺼내는 시간(클라이언트에서 잰 값)",
        "activity.txt": "pg_stat_activity 조회",
        "locks.txt": "pg_locks 조회(대기와 차단)",
        "table_stats.txt": "pg_stat_user_tables",
        "settings.txt": "autovacuum과 트랜잭션 설정",
        "table_options.txt": "표별 설정",
        "replication_slots.txt": "pg_replication_slots",
        "prepared_xacts.txt": "pg_prepared_xacts",
        "server_log.txt": "Postgres 서버 로그",
    },
)

if __name__ == "__main__":
    CASE.main(reproduce)
