"""08에서 서버 로그와 표, 인덱스 통계를 아직 모으지 않은 때."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _partial import derive

derive(
    Path(__file__).parent,
    pair="08-index-replacement",
    keep=(
        "history_latency.txt",
        "order_latency.txt",
        "activity.txt",
        "settings.txt",
        "columns.txt",
        "database_stats.txt",
        "checkpoint_stats.txt",
        "replication.txt",
    ),
)
