"""증거가 모자란 사례. 짝이 되는 사례의 증거에서 일부 파일만 그대로 옮김.

파일 안의 글은 바꾸지 않음. 알림, 시각, 원인 후보, 조치 후보는 짝과 같고 증거 id는 처음부터 다시 매김.
짝의 증거를 다시 모으면 이 사례의 `reproduce.py`도 다시 돌림.
"""

import argparse
import sys
from pathlib import Path

import yaml


def derive(directory: Path, pair: str, keep: tuple[str, ...]) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=directory, help="사례를 쓸 폴더")
    parser.add_argument("--declare", action="store_true", help="다른 사례와 인자를 맞춤. 하는 일은 같음")
    out = parser.parse_args().out

    source = directory.parent / pair
    case = yaml.safe_load((source / "case.yaml").read_text(encoding="utf-8"))
    kept = [item for item in case["evidence"] if item["file"] in keep]
    if missing := set(keep) - {item["file"] for item in kept}:
        raise SystemExit(f"짝에 없는 증거: {sorted(missing)}")
    case["evidence"] = [item | {"id": f"e{n:02}"} for n, item in enumerate(kept, 1)]
    (out / "evidence").mkdir(parents=True, exist_ok=True)
    text = "# reproduce.py가 만듦. 직접 고치지 않음\n"
    text += yaml.safe_dump(case, allow_unicode=True, sort_keys=False, width=100)
    (out / "case.yaml").write_text(text, encoding="utf-8")
    for item in kept:
        (out / "evidence" / item["file"]).write_bytes((source / "evidence" / item["file"]).read_bytes())
    if out.resolve() != directory.resolve():
        for name in ("answer.yaml", "reproduce.py"):
            (out / name).write_bytes((directory / name).read_bytes())
    print(f"만듦: {out}", file=sys.stderr)
