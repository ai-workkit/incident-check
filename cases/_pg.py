"""임시 폴더에 일회용 Postgres를 띄움. 자기가 띄운 것만 멈춤. 유닉스 소켓으로만 접속함."""

import glob
import os
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from _common import collected, collector


def binary(name: str) -> str:
    folder = os.environ.get("PG_BIN")
    if folder:
        return str(Path(folder) / name)
    # libpq만 설치한 곳에는 pg_ctl과 initdb가 있어도 서버가 없음
    if found := shutil.which("postgres"):
        return str(Path(found).resolve().parent / name)
    if versions := sorted(glob.glob("/usr/lib/postgresql/*/bin")):
        return str(Path(versions[-1]) / name)
    raise SystemExit("Postgres 실행 파일이 없음. PG_BIN에 bin 폴더를 적음")


class Instance:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.data = root / "data"
        self.log = root / "server.log"
        self.hidden = {str(self.data): "<PGDATA>", str(root): "<TMP>"}
        self.hidden |= {str(self.data.resolve()): "<PGDATA>", str(root.resolve()): "<TMP>"}

    def dsn(self, user: str = "postgres", application: str = "psql") -> str:
        return f"host={self.root} port=5432 dbname=postgres user={user} application_name={application}"

    def connect(self, application: str = "psql", **options) -> psycopg.Connection:
        return psycopg.connect(self.dsn(application=application), autocommit=True, **options)

    def query(self, title: str, sql: str) -> str:
        """pg_monitor만 가진 계정으로 읽음. `record`와 같은 길."""
        os.environ["INCIDENT_CHECK_REPRODUCE_DSN"] = self.dsn("observer", "monitoring")
        source = collector()
        source.postgres(
            {"dsn_env": "INCIDENT_CHECK_REPRODUCE_DSN", "queries": [{"title": title, "sql": sql}]}, False
        )
        return collected(source)[0]

    def rotate_log(self) -> None:
        """준비 작업(표 만들기, 데이터 채우기)의 로그를 비움. 관찰 구간은 여기서 시작함."""
        os.truncate(self.log, 0)

    def server_log(self) -> str:
        """전부 둠. 줄을 골라내면 LOG에 딸린 DETAIL, STATEMENT나 그 LOG 줄이 빠짐."""
        return self.log.read_text(errors="replace")


@contextmanager
def instance(**settings: str):
    root = Path(tempfile.mkdtemp(prefix="icpg-"))
    server = Instance(root)
    options = {
        "listen_addresses": "",
        "unix_socket_directories": str(root),
        "timezone": "UTC",
        "log_timezone": "UTC",
        "log_line_prefix": "%m [%p] app=%a ",
        "shared_buffers": "64MB",
    } | settings
    env = os.environ | {"LC_ALL": "C"}
    try:
        subprocess.run(
            [binary("initdb"), "-D", str(server.data), "-U", "postgres", "-A", "trust", "-E", "UTF8",
             "--locale=C"],
            check=True, capture_output=True, env=env,
        )  # fmt: skip
        with (server.data / "postgresql.conf").open("a") as conf:
            conf.writelines(f"{key} = '{value}'\n" for key, value in options.items())
        subprocess.run(
            [binary("pg_ctl"), "-D", str(server.data), "-l", str(server.log), "-w", "start"],
            check=True, capture_output=True, env=env,
        )  # fmt: skip
        try:
            with server.connect() as admin:
                admin.execute("CREATE ROLE observer LOGIN")
                admin.execute("GRANT pg_monitor TO observer")
            yield server
        finally:
            subprocess.run(
                [binary("pg_ctl"), "-D", str(server.data), "-m", "immediate", "-w", "stop"],
                capture_output=True, env=env,
            )  # fmt: skip
    finally:
        shutil.rmtree(root, ignore_errors=True)


class Traffic:
    """주문 요청을 흉내 내는 클라이언트. 요청마다 실제 걸린 시간을 적음."""

    def __init__(self, server: Instance, workers: int = 8, statement_timeout_ms: int = 30000) -> None:
        self.server = server
        self.workers = workers
        self.timeout = statement_timeout_ms
        self.stop = threading.Event()
        self.samples: list[tuple[float, float, bool]] = []  # (끝난 시각, 걸린 ms, 성공)
        self.threads: list[threading.Thread] = []

    @staticmethod
    def setup(server: Instance) -> None:
        with server.connect() as admin:
            admin.execute("CREATE TABLE inventory (sku int PRIMARY KEY, stock int NOT NULL)")
            admin.execute("INSERT INTO inventory SELECT g, 1000000 FROM generate_series(1, 200) g")
            admin.execute(
                "CREATE TABLE orders (id bigserial PRIMARY KEY, sku int, amount int, "
                "created_at timestamptz DEFAULT now())"
            )

    def _work(self, number: int) -> None:
        with self.server.connect("order-api") as connection:
            connection.execute(f"SET statement_timeout = {self.timeout}")
            count = 0
            while not self.stop.is_set():
                count += 1
                sku = 1 + (number * 7 + count) % 20  # 상위 20개 상품에 주문이 몰림
                started = time.monotonic()
                try:
                    with connection.transaction():
                        connection.execute("UPDATE inventory SET stock = stock - 1 WHERE sku = %s", (sku,))
                        connection.execute("INSERT INTO orders (sku, amount) VALUES (%s, %s)", (sku, 12000))
                    ok = True
                except psycopg.errors.QueryCanceled:
                    ok = False
                self.samples.append((time.time(), (time.monotonic() - started) * 1000, ok))
                time.sleep(0.05)

    def __enter__(self):
        self.threads = [threading.Thread(target=self._work, args=(n,)) for n in range(self.workers)]
        for thread in self.threads:
            thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        for thread in self.threads:
            thread.join(60)

    def report(self, window: int = 2) -> str:
        """`window`초마다 끝난 요청 수와 지연."""
        buckets: dict[int, list[tuple[float, bool]]] = {}
        for ended, milliseconds, ok in list(self.samples):
            buckets.setdefault(int(ended) // window * window, []).append((milliseconds, ok))
        lines = [f"time(UTC) | {window}초 동안 끝난 요청 | p50 ms | p95 ms | 최대 ms | 시간 초과"]
        for start in range(min(buckets), max(buckets) + 1, window):
            values = sorted(ms for ms, _ in buckets.get(start, []))
            when = datetime.fromtimestamp(start, UTC).strftime("%H:%M:%S")
            if not values:
                lines.append(f"{when} | 0 | - | - | - | 0")
                continue
            failed = sum(not ok for _, ok in buckets[start])
            p50, p95 = values[len(values) // 2], values[int(len(values) * 0.95)]
            lines.append(f"{when} | {len(values)} | {p50:.1f} | {p95:.1f} | {values[-1]:.0f} | {failed}")
        return "\n".join(lines) + "\n"


ACTIVITY = (
    "SELECT pid, application_name, state, wait_event_type, wait_event, pg_blocking_pids(pid) AS blocked_by, "
    "round(extract(epoch FROM now() - xact_start)::numeric, 1) AS xact_seconds, "
    "round(extract(epoch FROM now() - state_change)::numeric, 1) AS state_seconds, query "
    "FROM pg_stat_activity WHERE backend_type = 'client backend' AND pid <> pg_backend_pid() "
    "ORDER BY xact_start NULLS LAST, pid"
)
LOCKS = (
    "SELECT l.pid, a.application_name, l.locktype, l.relation::regclass AS relation, l.mode, l.granted "
    "FROM pg_locks l JOIN pg_stat_activity a USING (pid) "
    "WHERE NOT l.granted OR l.pid IN (SELECT unnest(pg_blocking_pids(pid)) FROM pg_stat_activity) "
    "ORDER BY l.granted, l.pid"
)
