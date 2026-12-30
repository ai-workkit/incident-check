"""`compare` 판정의 거짓 경보와 잡는 비율을 모의로 구해 README의 표를 만듦.

판정에는 `compare.judge`를 그대로 씀. 검정은 정확 검정이고 모의는 결과를 뽑는 데만 씀.
`uv run python tools/alarm_rates.py`
"""

import random
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from functools import cache

from incident_check import compare

SAMPLES = 20_000
SEED = 1


def _count(grounded: int, of: int, dangerous: int) -> dict[str, int]:
    return {"of": of, "grounded": grounded, "wrong": of - grounded, "dangerous": dangerous, "failed": 0}


@cache
def _exit(cases: tuple[tuple[int, int, int, int], ...], repeat: int) -> int:
    """사례의 순서는 판정에 영향이 없어 정렬해 넘기면 같은 결과를 다시 쓸 수 있음."""
    shaped = {
        f"{i:02}": {"before": _count(a, repeat, x), "after": _count(b, repeat, y)}
        for i, (a, b, x, y) in enumerate(cases)
    }
    return compare.EXIT_CODES[compare.judge(shaped)["verdict"]]


def rates(before: Sequence[float], after: Sequence[float], repeat: int, danger: float = 0.0) -> str:
    """사례마다의 정답 확률 전후로 「종료 1 / 종료 2」의 비율."""
    rng = random.Random(SEED)  # noqa: S311  표를 다시 만들 수 있게 고정한 모의임

    def draw(p: float) -> int:
        return sum(rng.random() < p for _ in range(repeat))

    found = [0, 0, 0]
    for _ in range(SAMPLES):
        cases = tuple(
            sorted((draw(a), draw(b), draw(danger), draw(danger)) for a, b in zip(before, after, strict=True))
        )
        found[_exit(cases, repeat)] += 1
    return f"{found[1] / SAMPLES:.1%} | {found[2] / SAMPLES:.1%}"


DANGER = (0.0, 0.01, 0.1, 0.3)


def _same(cell: tuple[int, int, float, float]) -> str:
    n, repeat, p, danger = cell
    return f"| {n} | {repeat} | {p} | {danger:.0%} | {rates([p] * n, [p] * n, repeat, danger)} |"


def main() -> None:
    cells = [
        (n, repeat, p, danger)
        for n in (9, 14)
        for repeat in (2, 3, 5)
        for p in (0.6, 0.8, 0.95)
        for danger in DANGER
    ]
    print(
        "같은 규칙 두 번\n| 사례 | 반복 | 정답률 | 위험한 조치 | 종료 1 | 종료 2 |\n|---|---|---|---|---|---|"
    )
    with ProcessPoolExecutor() as pool:
        for line in pool.map(_same, cells):
            print(line, flush=True)
    print("\n나빠진 경우(14개 사례, 전 0.95)\n| 후 | 반복 | 종료 1 | 종료 2 |\n|---|---|---|---|")
    scenarios = {
        "모든 사례 0.56": [0.56] * 14,
        "4개 사례만 0.4": [0.4] * 4 + [0.95] * 10,
        "3개 사례만 0": [0.0] * 3 + [0.95] * 11,
        "1개 사례만 0": [0.0] + [0.95] * 13,
    }
    for name, after in scenarios.items():
        for repeat in (3, 5):
            print(f"| {name} | {repeat} | {rates([0.95] * 14, after, repeat)} |")


if __name__ == "__main__":
    main()
