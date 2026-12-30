"""답에서 「다음에 먼저 볼 증거」로 고를 수 있는 목록.

모든 사례에 같은 목록을 보임. 사례마다 다르면 목록만 보고 증거가 모자란 사례인지 알 수 있음.
`case.yaml`에 넣지 않아 기존 사례의 해시와 저장된 결과가 그대로임.
"""

NEXT_EVIDENCE: dict[str, str] = {
    "app_log": "애플리케이션 로그",
    "broker_log": "Kafka 브로커 로그",
    "column_defs": "표의 열 정의",
    "db_log": "DB 서버 로그",
    "db_settings": "DB 설정값",
    "flink_jobs": "Flink 작업 목록과 체크포인트",
    "index_stats": "인덱스 목록과 크기, 사용 통계",
    "kafka_offsets": "Kafka 토픽 설정, 오프셋, 소비 위치",
    "locks": "잠금 대기와 보유(pg_locks)",
    "network": "앱, DB, 저장소 사이 네트워크 지표",
    "os_metrics": "DB 서버의 CPU, 디스크, 메모리 지표",
    "prepared_xacts": "2단계 커밋 대기 목록(pg_prepared_xacts)",
    "replication_slots": "복제 슬롯 목록",
    "sessions": "세션 목록과 대기 이벤트(pg_stat_activity)",
    "table_options": "표별 설정과 트랜잭션 ID 나이",
    "table_sizes": "표와 인덱스의 전체 크기",
    "table_snapshots": "Iceberg 표의 스냅샷",
    "table_stats": "표 통계(pg_stat_user_tables)",
    "taskmanager_log": "Flink TaskManager 로그",
    "wal_archive": "WAL 크기와 보관 통계",
}
