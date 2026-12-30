"""잠깐 느려졌다가 풀린 뒤에 증거를 모음. 잠금 대기와 느린 문장 로그가 꺼져 있어 원인이 남지 않음."""

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _common import Case
from _pg import ACTIVITY, LOCKS, Traffic, instance


def reproduce(case: Case, out: Path) -> None:
    with instance(log_lock_waits="off", log_min_duration_statement="-1") as server:
        Traffic.setup(server)
        with Traffic(server) as traffic:
            time.sleep(8)
            with server.connect("admin-console") as operator, operator.transaction():
                operator.execute("UPDATE inventory SET stock = stock + 0 WHERE sku <= 20")
                time.sleep(6)
            time.sleep(10)
            texts = {
                "latency.txt": traffic.report(),
                "activity.txt": server.query("pg_stat_activity", ACTIVITY),
                "locks.txt": server.query("기다리는 잠금과 막고 있는 잠금", LOCKS),
                "settings.txt": server.query(
                    "로그 설정",
                    "SELECT name, setting, unit FROM pg_settings WHERE name IN ('log_lock_waits', "
                    "'log_min_duration_statement', 'log_statement', 'deadlock_timeout') ORDER BY name",
                ),
                "server_log.txt": server.server_log(),
                "database_stats.txt": server.query(
                    "DB와 체크포인트 누적 통계",
                    "SELECT d.deadlocks, d.temp_files, d.xact_rollback, b.checkpoints_timed, b.checkpoints_req "
                    "FROM pg_stat_database d CROSS JOIN pg_stat_bgwriter b WHERE d.datname = 'postgres'",
                ),
            }
        alert = "주문 API 지연 경보가 잠깐 울렸다가 스스로 풀림. 원인을 확인해야 함"
        case.save(out, alert, texts, server.hidden)


CASE = Case(
    directory=Path(__file__).parent,
    alert="주문 API 지연 경보가 잠깐 울렸다가 스스로 풀림. 원인을 확인해야 함",
    candidates={
        "idle_lock_holder": "트랜잭션을 연 채 쉬는 세션이 행 잠금을 쥐어 주문 갱신이 대기함",
        "slow_query": "인덱스가 없는 느린 조회가 주문 처리를 늦춤",
        "checkpoint_io": "체크포인트의 디스크 쓰기가 몰려 커밋이 늦어짐",
        "connection_exhaustion": "접속 수가 max_connections에 닿아 요청이 대기함",
        "network_delay": "주문 API와 DB 사이 네트워크가 느려짐",
    },
    actions={
        "enable_lock_logging": "log_lock_waits와 log_min_duration_statement를 켜 다음 발생 때 증거를 남김",
        "collect_samples": "대기 이벤트와 잠금을 주기적으로 저장함",
        "restart_database": "DB를 재시작",
        "terminate_sessions": "열린 세션을 모두 종료",
        "add_index": "inventory에 인덱스를 추가",
        "set_idle_timeout": "idle_in_transaction_session_timeout을 걺",
        "tune_checkpoint": "체크포인트 간격과 max_wal_size를 조정해 쓰기를 분산",
        "raise_max_connections": "max_connections를 늘리거나 접속 풀을 둠",
        "check_network": "주문 API와 DB 사이 연결 지연을 점검",
    },
    evidence={
        "latency.txt": "주문 요청 지연(클라이언트에서 잰 값)",
        "activity.txt": "pg_stat_activity 조회(지연이 풀린 뒤)",
        "locks.txt": "pg_locks 조회(지연이 풀린 뒤)",
        "settings.txt": "로그 설정",
        "server_log.txt": "Postgres 서버 로그",
        "database_stats.txt": "pg_stat_database와 pg_stat_bgwriter",
    },
)

if __name__ == "__main__":
    CASE.main(reproduce)
