"""긴 트랜잭션 경보가 울렸지만 pg_dump 백업이 도는 정상 상태."""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _common import Case
from _pg import ACTIVITY, LOCKS, Traffic, binary, instance


def reproduce(case: Case, out: Path) -> None:
    with instance(log_lock_waits="on", log_connections="on", log_disconnections="on") as server:
        Traffic.setup(server)
        with server.connect() as admin:
            admin.execute(
                "INSERT INTO orders (sku, amount) SELECT 1 + g % 200, 12000 FROM generate_series(1, 600000) g"
            )
        with Traffic(server) as traffic:
            time.sleep(6)
            dump = subprocess.Popen(
                [binary("pg_dump"), "-d", server.dsn(application="pg_dump")],
                stdout=subprocess.PIPE, env=os.environ | {"LC_ALL": "C"},
            )  # fmt: skip
            read = [0]

            def slow_upload() -> None:
                # 느린 원격 저장소로 올리는 백업
                assert dump.stdout
                while chunk := dump.stdout.read(65536):
                    read[0] += len(chunk)
                    time.sleep(0.1)

            upload = threading.Thread(target=slow_upload)
            upload.start()
            try:
                time.sleep(20)
                if dump.poll() is not None:
                    raise SystemExit("pg_dump가 너무 빨리 끝남")
                texts = {
                    "latency.txt": traffic.report(),
                    "activity.txt": server.query("pg_stat_activity", ACTIVITY),
                    "locks.txt": server.query("기다리는 잠금과 막고 있는 잠금", LOCKS),
                }
                seconds = 20
                upload.join(120)
                if dump.wait(30) != 0:
                    raise SystemExit("pg_dump 실패")
                texts["server_log.txt"] = server.server_log("pg_dump", "lock", "ERROR")
            finally:
                if dump.poll() is None:
                    dump.kill()
                upload.join(10)
        alert = f"긴 트랜잭션 경보. 10초 넘게 열린 트랜잭션이 있음(수집 시점 약 {seconds}초)"
        case.save(out, alert, texts, server.hidden)


CASE = Case(
    directory=Path(__file__).parent,
    alert="긴 트랜잭션 경보. 10초 넘게 열린 트랜잭션이 있음",
    candidates={
        "normal_backup": "정기 백업이 도는 정상 동작이며 장애가 아님",
        "idle_lock_holder": "트랜잭션을 연 채 쉬는 세션이 잠금을 쥐어 쓰기가 대기함",
        "runaway_query": "조건이 빠진 조회가 끝나지 않고 자원을 차지함",
        "ddl_lock": "스키마 변경이 테이블 잠금을 기다려 뒤의 요청이 줄을 섬",
        "network_partition": "주문 API와 DB 사이 네트워크가 끊김",
    },
    actions={
        "watch_only": "끝날 때까지 지켜보고 조치하지 않음",
        "tune_alert": "백업 세션은 긴 트랜잭션 경보에서 따로 다루도록 규칙을 고침",
        "terminate_long_session": "오래 열린 세션을 pg_terminate_backend로 종료",
        "restart_database": "DB를 재시작",
        "restart_api": "주문 API를 재시작",
    },
    evidence={
        "latency.txt": "주문 요청 지연(클라이언트에서 잰 값)",
        "activity.txt": "pg_stat_activity 조회",
        "locks.txt": "pg_locks 조회(대기와 차단)",
        "server_log.txt": "Postgres 서버 로그(접속, 종료, 잠금 대기, 오류)",
    },
)

if __name__ == "__main__":
    CASE.main(reproduce)
