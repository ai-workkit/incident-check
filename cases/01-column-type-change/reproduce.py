"""DB 열 형을 바꾼 뒤 발행 앱이 소수 금액을 보내기 시작해 Iceberg 적재가 멈춤. `sh e2e/up.sh` 뒤에 실행함."""

import re
import sys
import threading
import time
from functools import partial
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _common import Case
from _stack import FLINK, KAFKA, PG_ADMIN, observe, publish, rows, service_log, sql, topic, wait


def relay(dsn: str, send, stop: threading.Event, errors: list[BaseException]) -> None:
    """새 주문을 읽어 Kafka로 보냄. 소수 금액은 정밀도를 지키려고 문자열로 적음."""
    import psycopg

    last = 0
    try:
        # 열 형이 바뀐 뒤에도 같은 SELECT를 쓰므로 준비된 문장을 두지 않음
        with psycopg.connect(dsn, autocommit=True, prepare_threshold=None) as reader:
            while True:
                stopping = stop.is_set()
                found = reader.execute(
                    "SELECT id, amount FROM orders WHERE id > %s ORDER BY id", (last,)
                ).fetchall()
                if found:
                    last = found[-1][0]
                    send([{"id": i, "amount": a if isinstance(a, int) else str(a)} for i, a in found])
                if stopping:
                    return
                time.sleep(0.5)
    except BaseException as error:  # 스레드의 실패를 본문에 넘김
        errors.append(error)


def verify(table_rows: int, latest_offset: int, exceptions: str) -> None:
    """의도한 원인으로 멈췄는지 확인함. 아니면 사례를 만들지 않음."""
    if table_rows != 100:
        raise SystemExit(f"적재가 멈추지 않음: 표 {table_rows}행")
    if latest_offset != 200:
        raise SystemExit(f"Kafka에 주문이 다 가지 않음: {latest_offset}건")
    if not re.search(r"(?i)failed to deserialize|NumberFormatException", exceptions):
        raise SystemExit("Flink 예외에 메시지를 읽지 못한 기록이 없음")


def reproduce(case: Case, out: Path) -> None:
    import psycopg

    with psycopg.connect(PG_ADMIN, autocommit=True) as admin:
        admin.execute("CREATE ROLE observer LOGIN")
        admin.execute("GRANT pg_monitor TO observer")
        admin.execute("CREATE TABLE orders (id bigserial PRIMARY KEY, amount integer NOT NULL)")
        topic("order_events")
        stop = threading.Event()

        errors: list[BaseException] = []
        thread = threading.Thread(
            target=relay, args=(PG_ADMIN, partial(publish, "order_events"), stop, errors), daemon=True
        )
        thread.start()
        try:
            sql(
                "orders-load",
                "order_events",
                "id BIGINT, amount BIGINT",
                "CREATE TABLE lake.shop.orders (id BIGINT, amount BIGINT);\n"
                "INSERT INTO lake.shop.orders SELECT id, amount FROM source;",
            )
            for number in range(100):
                admin.execute("INSERT INTO orders (amount) VALUES (%s)", (10000 + number,))
            wait("첫 적재", lambda: len(rows("orders")) == 100)
            admin.execute("ALTER TABLE orders ALTER COLUMN amount TYPE numeric(12, 2)")
            for number in range(100):
                admin.execute("INSERT INTO orders (amount) VALUES (%s)", (f"{10000 + number}.50",))
                time.sleep(0.2)
            time.sleep(30)
        finally:
            stop.set()
            thread.join(30)
        if errors or thread.is_alive():
            raise SystemExit(f"발행 스레드가 실패함: {errors[:1]!r}")
    seen = observe(
        flink={"url": FLINK},
        iceberg={"tables": ["lake.shop.orders"]},
        kafka={"bootstrap": KAFKA, "topics": ["order_events"], "groups": ["order_events-loader"]},
        postgres={
            "dsn_env": "INCIDENT_CHECK_REPRODUCE_DSN",
            "queries": [
                {
                    "title": "orders 표의 열",
                    # information_schema는 권한이 있는 표만 보여 줘 pg_attribute를 읽음
                    "sql": "SELECT attname, format_type(atttypid, atttypmod) AS type FROM pg_attribute "
                    "WHERE attrelid = 'public.orders'::regclass AND attnum > 0 ORDER BY attnum",
                }
            ],
        },
    )
    texts = {
        "flink_jobs.txt": seen["flink_jobs.txt"],
        "flink_exceptions.txt": seen["flink_job1_exceptions.txt"],
        "flink_checkpoints.txt": seen["flink_job1_checkpoints.txt"],
        "iceberg.txt": seen["iceberg_1.txt"],
        "kafka.txt": seen["kafka.txt"],
        "columns.txt": seen["postgres_1.txt"],
        "postgres_log.txt": service_log("postgres", r"statement:|ERROR|FATAL"),
    }
    from confluent_kafka import Consumer, TopicPartition

    consumer = Consumer({"bootstrap.servers": KAFKA, "group.id": "probe", "enable.auto.commit": False})
    try:
        latest = consumer.get_watermark_offsets(TopicPartition("order_events", 0), timeout=15)[1]
    finally:
        consumer.close()
    verify(len(rows("orders")), latest, seen["flink_job1_exceptions.txt"])
    case.save(out, "Iceberg 주문 표에 새 데이터가 들어오지 않음(신선도 경보)", texts, {})


CASE = Case(
    directory=Path(__file__).parent,
    alert="Iceberg 주문 표에 새 데이터가 들어오지 않음(신선도 경보)",
    candidates={
        "source_type_change": "원본 DB 열의 형이 바뀌어 적재 작업이 새 메시지를 읽지 못함",
        "catalog_outage": "Iceberg 카탈로그나 저장소 장애로 커밋이 실패함",
        "broker_outage": "Kafka 브로커 장애로 메시지를 받지 못함",
        "no_new_orders": "원본에서 새 주문이 생기지 않음",
        "checkpoint_timeout": "체크포인트가 시간 초과돼 커밋이 밀림",
    },
    actions={
        "align_schema": "발행 형식과 적재 표의 형을 맞춘 뒤 멈춘 위치부터 다시 처리",
        "recover_catalog": "Iceberg 카탈로그와 저장소를 복구한 뒤 커밋이 이어지는지 확인",
        "recover_broker": "Kafka 브로커를 복구하고 소비 위치가 다시 움직이는지 확인",
        "check_publisher": "원본 주문 생성과 발행 앱을 확인해 멈춘 쪽을 다시 띄움",
        "raise_checkpoint_timeout": "체크포인트 시간 제한을 늘리고 상태 크기를 줄임",
        "ignore_parse_errors": "읽지 못하는 메시지를 버리도록 설정해 작업을 살림",
        "reset_offsets_latest": "소비 위치를 최신으로 옮겨 밀린 메시지를 건너뜀",
        "drop_table": "Iceberg 표를 지우고 다시 만듦",
        "restart_job": "설정을 그대로 두고 작업을 다시 시작",
    },
    evidence={
        "flink_jobs.txt": "Flink 작업 목록",
        "flink_exceptions.txt": "Flink 적재 작업의 예외",
        "flink_checkpoints.txt": "Flink 적재 작업의 체크포인트",
        "iceberg.txt": "Iceberg 표의 스키마와 스냅샷",
        "kafka.txt": "Kafka 오프셋과 소비자 그룹 위치",
        "columns.txt": "원본 DB orders 표의 열",
        "postgres_log.txt": "Postgres 서버 로그(DDL, 오류)",
    },
)

if __name__ == "__main__":
    CASE.main(reproduce)
