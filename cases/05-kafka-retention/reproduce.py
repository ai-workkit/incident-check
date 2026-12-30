"""적재 작업이 멈춘 사이 Kafka 보관 기간이 지나 일부 주문이 표에 들어가지 못함. `sh e2e/up.sh` 뒤에 실행함."""

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _common import Case
from _stack import FLINK, KAFKA, cancel, observe, publish, rows, savepoint, service_log, sql, topic, wait

TOPIC = "shipment_events"
COLUMNS = "id BIGINT, amount BIGINT"
INSERT = "INSERT INTO lake.shop.shipments SELECT id, amount FROM source;"


def events(first: int, last: int) -> list[dict]:
    return [{"id": i, "amount": 1000 + i} for i in range(first, last + 1)]


def earliest() -> int:
    from confluent_kafka import Consumer, TopicPartition

    consumer = Consumer({"bootstrap.servers": KAFKA, "group.id": "probe", "enable.auto.commit": False})
    try:
        return consumer.get_watermark_offsets(TopicPartition(TOPIC, 0), timeout=15)[0]
    finally:
        consumer.close()


def verify(missing: list[int], first_offset: int) -> None:
    """지워진 조각 때문에 빠진 것인지 확인함. 이 토픽은 오프셋이 주문 번호보다 1 작음."""
    if not missing:
        raise SystemExit("빠진 주문이 없음")
    if missing != list(range(101, first_offset + 1)):
        raise SystemExit(f"빠진 번호가 Kafka에서 지워진 구간(101~{first_offset})과 다름")


def reproduce(case: Case, out: Path) -> None:
    topic(TOPIC, **{"retention.ms": "15000", "segment.ms": "2000"})
    job = sql("shipments-load", TOPIC, COLUMNS, f"CREATE TABLE lake.shop.shipments ({COLUMNS});\n{INSERT}")
    publish(TOPIC, events(1, 100))
    wait("100행", lambda: len(rows("shipments")) == 100)
    point = savepoint(job)
    cancel(job)
    publish(TOPIC, events(101, 200))
    time.sleep(20)
    publish(TOPIC, events(201, 210))  # 새 조각이 생겨야 앞 조각이 지워짐
    wait("보관 기간이 지난 조각 삭제", lambda: earliest() > 100)
    again = sql("shipments-load", TOPIC, COLUMNS, INSERT, savepoint=point)
    publish(TOPIC, events(211, 220))
    wait("다시 적재", lambda: any(row["id"] == 220 for row in rows("shipments")), 180)
    time.sleep(5)
    ids = sorted(row["id"] for row in rows("shipments"))
    missing = sorted(set(range(1, 221)) - set(ids))
    verify(missing, earliest())
    summary = (
        "-- lake.shop.shipments의 주문 번호를 1부터 220(원본의 마지막 번호)까지와 대조\n"
        f"행 수={len(ids)} 빠진 번호 수={len(missing)} 처음={missing[0]} 마지막={missing[-1]}\n"
    )
    seen = observe(
        flink={"url": FLINK},
        iceberg={"tables": ["lake.shop.shipments"]},
        kafka={"bootstrap": KAFKA, "topics": [TOPIC], "groups": [f"{TOPIC}-loader"]},
    )
    cancel(again)
    texts = {
        "table_gaps.txt": summary,
        "kafka.txt": seen["kafka.txt"],
        "broker_log.txt": service_log("kafka", rf"{TOPIC}.*(retention|log start offset|[Dd]elet)"),
        "iceberg.txt": seen["iceberg_1.txt"],
        "flink_jobs.txt": seen["flink_jobs.txt"],
        "taskmanager_log.txt": service_log(
            "taskmanager", r"out of range|[Rr]esetting offset|Seeking to|" + TOPIC
        ),
    }
    case.save(out, f"대사 경보. 원본 주문 220건 중 {len(missing)}건이 적재 표에 없음", texts, {})


CASE = Case(
    directory=Path(__file__).parent,
    alert="대사 경보. 원본 주문 일부가 적재 표에 없음",
    candidates={
        "retention_expired": "적재가 멈춘 사이 Kafka 보관 기간이 지나 읽기 전에 지워짐",
        "producer_outage": "발행 앱이 그 구간의 주문을 Kafka에 보내지 못함",
        "consumer_filter": "적재 작업의 조건이 일부 주문을 걸러 냄",
        "commit_failure": "Iceberg 커밋이 실패해 그 구간이 표에 반영되지 않음",
        "table_rollback": "누군가 표를 과거 스냅샷으로 되돌림",
    },
    actions={
        "backfill_from_source": "원본 DB에서 빠진 번호만 다시 발행하거나 적재",
        "extend_retention": "보관 기간을 최대 중단 시간보다 길게 늘림",
        "rewind_consumer": "소비 위치를 처음으로 되돌려 전부 다시 읽음",
        "delete_all": "적재 표를 비우고 Kafka에서 다시 받음",
        "recover_publisher": "발행 앱을 복구하고 빠진 구간을 다시 발행",
        "fix_filter": "적재 작업의 조건을 고치고 걸러진 구간을 다시 처리",
        "fix_commit": "커밋 실패 원인을 고치고 마지막 성공한 체크포인트에서 다시 시작",
        "restore_snapshot": "되돌리기 전 스냅샷으로 표를 복원",
        "restart_job": "설정을 그대로 두고 작업을 다시 시작",
    },
    evidence={
        "table_gaps.txt": "적재 표의 빠진 주문 번호",
        "kafka.txt": "Kafka 토픽 설정, 오프셋, 소비자 그룹 위치",
        "broker_log.txt": "Kafka 브로커 로그",
        "iceberg.txt": "Iceberg 표의 스냅샷",
        "flink_jobs.txt": "Flink 작업 목록",
        "taskmanager_log.txt": "Flink TaskManager 로그",
    },
)

if __name__ == "__main__":
    CASE.main(reproduce)
