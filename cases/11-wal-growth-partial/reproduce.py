"""02에서 슬롯, 설정, 서버 로그를 아직 모으지 않은 때."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _partial import derive

derive(
    Path(__file__).parent,
    pair="02-replication-slot-wal",
    keep=("wal_size.txt", "archiver.txt", "activity.txt"),
)
