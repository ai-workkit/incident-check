"""09에서 세션 목록, 2단계 커밋 목록, 설정, 서버 로그를 아직 모으지 않은 때."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _partial import derive

derive(
    Path(__file__).parent,
    pair="09-queue-slowdown",
    keep=("latency.txt", "locks.txt", "table_stats.txt", "table_options.txt", "replication_slots.txt"),
)
