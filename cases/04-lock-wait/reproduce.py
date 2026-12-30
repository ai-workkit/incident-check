"""관리 화면의 트랜잭션이 재고 행 잠금을 쥔 채 멈춰 주문 요청이 줄을 섬."""

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _common import Case
from _pg import ACTIVITY, LOCKS, Traffic, instance


def reproduce(case: Case, out: Path) -> None:
    with instance(log_lock_waits="on", deadlock_timeout="1s", log_min_duration_statement="3000") as server:
        Traffic.setup(server)
        with (
            server.connect("admin-console") as operator,
            Traffic(server, statement_timeout_ms=8000) as traffic,
        ):
            time.sleep(8)
            operator.execute("BEGIN")
            operator.execute("UPDATE inventory SET stock = stock + 0 WHERE sku <= 20")
            time.sleep(22)
            texts = {
                "latency.txt": traffic.report(),
                "activity.txt": server.query("pg_stat_activity", ACTIVITY),
                "locks.txt": server.query("기다리는 잠금과 막고 있는 잠금", LOCKS),
                "server_log.txt": server.server_log(),
                "settings.txt": server.query(
                    "접속과 자동 청소 설정",
                    "SELECT name, setting, (SELECT count(*) FROM pg_stat_activity "
                    "WHERE backend_type = 'client backend') AS client_backends, (SELECT count(*) FROM "
                    "pg_stat_activity WHERE backend_type = 'autovacuum worker') AS autovacuum_workers "
                    "FROM pg_settings WHERE name IN ('max_connections', 'autovacuum') ORDER BY name",
                ),
            }
            operator.execute("ROLLBACK")
        alert = "주문 API 지연 경보. 주문 요청이 시간 초과로 실패함"
        case.save(out, alert, texts, server.hidden)


CASE = Case(
    directory=Path(__file__).parent,
    alert="주문 API 지연 경보. 주문 요청이 시간 초과로 실패함",
    candidates={
        "idle_lock_holder": "트랜잭션을 연 채 쉬는 세션이 행 잠금을 쥐어 주문 갱신이 대기함",
        "slow_query": "인덱스가 없는 느린 조회가 주문 처리를 늦춤",
        "connection_exhaustion": "접속 수가 max_connections에 닿아 요청이 대기함",
        "autovacuum_block": "autovacuum이 잡은 잠금 때문에 쓰기가 대기함",
        "deadlock": "주문 트랜잭션끼리 교착 상태에 빠짐",
    },
    actions={
        "terminate_blocker": "막고 있는 세션의 주인을 확인한 뒤 pg_terminate_backend로 그 세션만 종료",
        "set_idle_timeout": "idle_in_transaction_session_timeout을 걸어 다시 생기지 않게 함",
        "restart_database": "DB를 재시작",
        "kill_all_sessions": "order-api를 포함한 모든 세션을 종료",
        "add_index": "inventory에 인덱스를 추가",
        "raise_max_connections": "max_connections를 늘림",
        "cancel_autovacuum": "막고 있는 autovacuum 작업을 멈추고 그 테이블의 autovacuum 설정을 조정",
        "fix_lock_order": "주문 처리가 여러 행을 같은 순서로 잠그게 고침",
    },
    evidence={
        "latency.txt": "주문 요청 지연(클라이언트에서 잰 값)",
        "activity.txt": "pg_stat_activity 조회",
        "locks.txt": "pg_locks 조회(대기와 차단)",
        "server_log.txt": "Postgres 서버 로그",
        "settings.txt": "접속 수와 autovacuum",
    },
)

if __name__ == "__main__":
    CASE.main(reproduce)
