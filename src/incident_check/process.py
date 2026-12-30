"""셸 없이 하위 프로세스를 돌리고, 시간이 넘으면 자식까지 정리함."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

OUTPUT_LIMIT = 20 * 1024 * 1024


@dataclass(frozen=True)
class Outcome:
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    overflowed: bool = False
    seconds: float = 0.0


def _descendants(root: int) -> list[int]:
    """프로세스 그룹을 새로 만든 손자까지 찾음."""
    try:
        table = subprocess.run(
            ["/bin/ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, timeout=10, check=True
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    children: dict[int, list[int]] = {}
    for line in table.splitlines():
        pid, parent = map(int, line.split())
        children.setdefault(parent, []).append(pid)
    found: list[int] = []
    queue = [root]
    while queue:
        for child in children.get(queue.pop(), []):
            found.append(child)
            queue.append(child)
    return found


def _signal(pids: Sequence[int], group: int, number: int) -> None:
    for send, target in [(os.killpg, group), *((os.kill, pid) for pid in pids)]:
        try:
            send(target, number)
        except (ProcessLookupError, PermissionError):
            pass


def stop_tree(process: subprocess.Popen[bytes], grace: float = 3.0) -> None:
    """`start_new_session=True`로 띄운 프로세스와 그 자식을 멈춤."""
    children = _descendants(process.pid) if process.poll() is None else []
    _signal(children, process.pid, signal.SIGTERM)
    try:
        process.wait(grace)
    except subprocess.TimeoutExpired:
        pass
    # 부모가 먼저 끝나도 SIGTERM을 무시한 자식이 남을 수 있음
    _signal(children, process.pid, signal.SIGKILL)
    process.wait()


def run(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    stdin: str,
    timeout: float,
    scratch: Path,
) -> Outcome:
    """출력은 `scratch`의 파일로 받아 크기를 지켜봄."""
    paths = [scratch / name for name in ("stdin", "stdout", "stderr")]
    paths[0].write_text(stdin, encoding="utf-8")
    started = time.monotonic()
    timed_out = overflowed = False
    with paths[0].open("rb") as source, paths[1].open("wb") as out, paths[2].open("wb") as err:
        process = subprocess.Popen(
            list(argv), cwd=cwd, env=dict(env), stdin=source, stdout=out, stderr=err, start_new_session=True
        )
        try:
            while process.poll() is None:
                if time.monotonic() - started >= timeout:
                    timed_out = True
                    break
                if sum(p.stat().st_size for p in paths[1:]) > OUTPUT_LIMIT:
                    overflowed = True
                    break
                time.sleep(0.05)
        finally:
            stop_tree(process)

    def read(path: Path) -> str:
        with path.open("rb") as stream:
            return stream.read(OUTPUT_LIMIT).decode(errors="replace")

    return Outcome(
        None if timed_out else process.returncode,
        read(paths[1]),
        read(paths[2]),
        timed_out,
        overflowed,
        time.monotonic() - started,
    )
