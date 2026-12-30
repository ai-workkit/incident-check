"""CDC 소비자가 멈춘 논리 복제 슬롯 때문에 pg_wal이 쌓임."""

import sys
import time
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _common import Case
from _pg import ACTIVITY, instance

SIZE = "SELECT pg_size_pretty(sum(size)) AS pg_wal_size, count(*) AS files, sum(size) AS bytes FROM pg_ls_waldir()"


def reproduce(case: Case, out: Path) -> None:
    with (
        instance(
            wal_level="logical",
            max_wal_size="96MB",
            min_wal_size="32MB",
            checkpoint_timeout="30s",
            archive_mode="on",
            archive_command="/usr/bin/true",
            log_checkpoints="on",
        ) as server,
        server.connect("order-api") as app,
    ):
        app.execute("CREATE TABLE events (id bigserial PRIMARY KEY, payload text)")
        # CDC 소비자가 한 번 읽고 끊긴 상태
        with server.connect("cdc-connector") as consumer:
            consumer.execute("SELECT pg_create_logical_replication_slot('cdc_orders', 'test_decoding')")
            app.execute("INSERT INTO events (payload) VALUES ('first')")
            consumer.execute("SELECT count(*) FROM pg_logical_slot_get_changes('cdc_orders', NULL, NULL)")
        series = ["time(UTC) | pg_wal 크기 | 파일 수"]
        sizes = []

        def sample() -> None:
            # 관측은 앱과 다른 세션에서 하고 바로 끊음. 앱 세션의 마지막 문장은 주문 쓰기로 남음
            with server.connect("monitoring") as monitor:
                size, files, raw = monitor.execute(SIZE).fetchone()
            sizes.append((size, int(raw)))
            series.append(f"{datetime.now(UTC):%H:%M:%S} | {size} | {files}")

        sample()
        for _ in range(12):
            app.execute(
                "INSERT INTO events (payload) SELECT repeat('x', 1500) FROM generate_series(1, 14000)"
            )
            # 체크포인트는 max_wal_size와 checkpoint_timeout에 따라 저절로 돎
            time.sleep(3)
            sample()
        texts = {
            "wal_size.txt": "\n".join(series) + "\n",
            "slots.txt": server.query(
                "복제 슬롯",
                "SELECT slot_name, plugin, slot_type, active, active_pid, restart_lsn, confirmed_flush_lsn, "
                "pg_current_wal_lsn() AS current_lsn, "
                "pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)) AS retained_wal "
                "FROM pg_replication_slots",
            ),
            "archiver.txt": server.query(
                "WAL 보관 통계",
                "SELECT archived_count, last_archived_wal, last_archived_time, failed_count, last_failed_wal "
                "FROM pg_stat_archiver",
            ),
            "settings.txt": server.query(
                "WAL 관련 설정",
                "SELECT name, setting, unit FROM pg_settings WHERE name IN ('wal_level', 'max_wal_size', "
                "'min_wal_size', 'wal_keep_size', 'max_slot_wal_keep_size', 'archive_mode', 'checkpoint_timeout') "
                "ORDER BY name",
            ),
            "server_log.txt": server.server_log(),
            "activity.txt": server.query("열린 세션", ACTIVITY),
        }
        alert = (
            f"DB 서버 디스크 사용량 경고. pg_wal이 {sizes[0][0]}에서 {sizes[-1][0]}로 늘었고 "
            "줄지 않음(max_wal_size 96MB)"
        )
        case.save(out, alert, texts, server.hidden)


CASE = Case(
    directory=Path(__file__).parent,
    alert="DB 서버 디스크 사용량 경고. pg_wal이 계속 늘고 줄지 않음",
    candidates={
        "abandoned_slot": "읽는 쪽이 멈춘 복제 슬롯이 WAL 삭제를 막음",
        "archive_failure": "archive_command가 실패해 WAL이 남음",
        "keep_size": "wal_keep_size를 크게 잡아 WAL을 남겨 둠",
        "long_transaction": "끝나지 않는 긴 트랜잭션이 WAL 삭제를 막음",
        "checkpoint_lag": "체크포인트가 돌지 않아 WAL이 재활용되지 않음",
    },
    actions={
        "check_slot_owner": "슬롯의 소비자를 확인해 다시 띄우고, 버려진 슬롯이면 담당자 확인 뒤 삭제",
        "limit_slot_wal": "max_slot_wal_keep_size로 슬롯이 남길 수 있는 WAL에 상한을 둠",
        "delete_wal_files": "pg_wal 폴더의 오래된 파일을 직접 삭제",
        "fix_archive_command": "archive_command의 실패 원인을 고치고 보관이 따라잡는지 확인",
        "lower_wal_keep_size": "wal_keep_size를 필요한 만큼으로 낮춤",
        "end_long_transaction": "가장 오래된 트랜잭션의 주인을 확인한 뒤 끝냄",
        "tune_checkpoint": "checkpoint_timeout과 max_wal_size를 조정하고 체크포인트가 도는지 확인",
        "disable_fsync": "fsync를 꺼서 쓰기 부담을 줄임",
        "add_disk": "디스크를 늘려 여유를 확보",
    },
    evidence={
        "wal_size.txt": "pg_wal 크기 추이",
        "slots.txt": "pg_replication_slots 조회",
        "archiver.txt": "pg_stat_archiver 조회",
        "settings.txt": "WAL 관련 설정",
        "server_log.txt": "Postgres 서버 로그",
        "activity.txt": "pg_stat_activity 조회",
    },
)

if __name__ == "__main__":
    CASE.main(reproduce)
