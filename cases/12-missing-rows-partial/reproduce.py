"""05에서 Kafka와 Flink 로그를 아직 모으지 않은 때."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _partial import derive

derive(
    Path(__file__).parent,
    pair="05-kafka-retention",
    keep=("table_gaps.txt", "iceberg.txt", "flink_jobs.txt"),
)
