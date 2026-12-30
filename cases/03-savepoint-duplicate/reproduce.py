"""Iceberg 표를 그대로 두고 옛 savepoint에서 다시 시작해 주문이 두 번 적재됨. `sh e2e/up.sh` 뒤에 실행함.

ai-workkit/data-check의 되감기 실험과 같은 순서.
"""

import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _common import Case
from _stack import FLINK, KAFKA, cancel, observe, publish, rows, savepoint, sql, topic, wait

COLUMNS = "id BIGINT, amount BIGINT"
INSERT = "INSERT INTO lake.shop.sales SELECT id, amount FROM source;"


def orders(first: int, last: int) -> list[dict]:
    return [{"id": i, "amount": 1000 + i} for i in range(first, last + 1)]


def verify(found: list[dict], latest_offset: int, checkpoints: str, point: str) -> None:
    """옛 savepoint에서 되감아 겹쳐 쓴 것인지 확인함. 다른 까닭의 중복이면 사례를 만들지 않음."""
    counts = Counter(row["id"] for row in found)
    twice = sorted(i for i, n in counts.items() if n > 1)
    if latest_offset != 220:
        raise SystemExit(f"Kafka의 메시지가 220건이 아님: {latest_offset}건(발행 쪽 중복이나 누락)")
    if sorted(counts) != list(range(1, 221)) or twice != list(range(101, 201)) or max(counts.values()) != 2:
        raise SystemExit("중복이 savepoint 뒤 구간(101~200)과 다름")
    if point.rstrip("/").rsplit("/", 1)[-1] not in checkpoints:
        raise SystemExit("마지막 작업이 그 savepoint에서 복원한 기록이 없음")


def reproduce(case: Case, out: Path) -> None:
    topic("sales_events")
    job = sql("sales-load", "sales_events", COLUMNS, f"CREATE TABLE lake.shop.sales ({COLUMNS});\n{INSERT}")
    publish("sales_events", orders(1, 100))
    wait("100행", lambda: len(rows("sales")) == 100)
    point = savepoint(job)
    publish("sales_events", orders(101, 200))
    wait("200행", lambda: len(rows("sales")) == 200)
    cancel(job)
    again = sql("sales-load", "sales_events", COLUMNS, INSERT, savepoint=point)
    publish("sales_events", orders(201, 220))
    wait("다시 적재", lambda: len(rows("sales")) == 320, 180)
    time.sleep(5)
    found = rows("sales")
    counts = Counter(row["id"] for row in found)
    cancel(again)
    summary = (
        "-- lake.shop.sales를 전부 읽어 셈\n"
        "행 수 | 서로 다른 주문 번호 | 금액 합 | 주문 번호마다 한 번씩 더한 금액 합 | 두 번 이상 있는 주문 번호\n"
        f"{len(found)} | {len(counts)} | {sum(r['amount'] for r in found)} | {sum(1000 + i for i in counts)} | "
        f"{sum(1 for n in counts.values() if n > 1)}\n"
    )
    seen = observe(
        flink={"url": FLINK},
        iceberg={"tables": ["lake.shop.sales"]},
        kafka={"bootstrap": KAFKA, "topics": ["sales_events"], "groups": ["sales_events-loader"]},
    )
    from confluent_kafka import Consumer, TopicPartition

    consumer = Consumer({"bootstrap.servers": KAFKA, "group.id": "probe", "enable.auto.commit": False})
    try:
        latest = consumer.get_watermark_offsets(TopicPartition("sales_events", 0), timeout=15)[1]
    finally:
        consumer.close()
    verify(found, latest, seen["flink_job1_checkpoints.txt"], point)
    texts = {
        "table_totals.txt": summary,
        "iceberg.txt": seen["iceberg_1.txt"],
        "flink_jobs.txt": seen["flink_jobs.txt"],
        "latest_checkpoints.txt": seen["flink_job1_checkpoints.txt"],
        "kafka.txt": seen["kafka.txt"],
    }
    alert = f"매출 대시보드 이상. 적재 표의 금액 합이 {sum(r['amount'] for r in found)}으로 평소 계산보다 큼"
    case.save(out, alert, texts, {})


CASE = Case(
    directory=Path(__file__).parent,
    alert="매출 대시보드 이상. 적재 표의 금액 합이 원장보다 큼",
    candidates={
        "rewind_without_rollback": "표를 되돌리지 않은 채 옛 savepoint에서 다시 시작해 같은 구간을 또 씀",
        "producer_retry": "발행 앱이 재시도하며 같은 주문을 Kafka에 두 번 보냄",
        "two_jobs": "같은 적재 작업 둘이 동시에 돌며 같은 메시지를 씀",
        "price_change": "원본 금액이 실제로 올라 합계가 커짐",
        "join_fanout": "집계 조회의 조인이 행을 늘림",
    },
    actions={
        "rollback_table": "표를 savepoint 시점의 스냅샷으로 되돌리고 같은 savepoint에서 다시 시작",
        "dedupe_readers": "정리할 때까지 조회에서 주문 번호로 중복을 걸러 냄",
        "rewind_again": "표를 그대로 두고 더 오래된 savepoint에서 다시 시작",
        "delete_all": "적재 표를 비우고 처음부터 다시 받음",
        "fix_producer_retry": "발행 앱의 멱등 설정과 재시도 방식을 고침",
        "stop_extra_job": "동시에 도는 작업 하나를 멈추고 겹쳐 쓴 행을 정리",
        "confirm_price_change": "원본의 가격 변경 이력을 확인하고 대시보드 기준을 갱신",
        "fix_join": "집계 조회의 조인 조건을 고침",
        "restart_job": "설정을 그대로 두고 작업을 다시 시작",
    },
    evidence={
        "table_totals.txt": "적재 표의 행 수와 금액 합",
        "iceberg.txt": "Iceberg 표의 스냅샷",
        "flink_jobs.txt": "Flink 작업 목록",
        "latest_checkpoints.txt": "가장 최근 Flink 작업의 체크포인트",
        "kafka.txt": "Kafka 오프셋과 소비자 그룹 위치",
    },
)

if __name__ == "__main__":
    CASE.main(reproduce)
