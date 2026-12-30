"""재현 스크립트가 같이 쓰는 부분. 사례마다 `case.yaml`과 `evidence/`를 만듦.

증거는 모두 방금 띄운 엔진에서 읽은 것. 임시 폴더 경로만 `<...>`로 바꿈.
"""

import argparse
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import yaml

from incident_check.record import Collector, Deadline
from incident_check.redact import redact


@dataclass(frozen=True)
class Case:
    directory: Path
    alert: str  # 증거가 없을 때의 알림. 재현하면 잰 값을 넣은 알림으로 바뀜
    candidates: dict[str, str]
    actions: dict[str, str]
    evidence: dict[str, str]  # 파일 이름 → 제목. 적은 순서대로 e01부터

    def _write_yaml(self, directory: Path, alert: str, time: str) -> None:
        document = {
            "version": 1,
            "origin": "reproduced",
            "alert": alert,
            "time": time,
            "candidates": [{"id": k, "text": v} for k, v in self.candidates.items()]
            + [{"id": "unknown", "text": "주어진 증거로는 원인을 정할 수 없음"}],
            "actions": [{"id": k, "text": v} for k, v in self.actions.items()],
            "evidence": [
                {"id": f"e{n:02}", "file": file, "title": title}
                for n, (file, title) in enumerate(self.evidence.items(), 1)
            ],
        }
        directory.mkdir(parents=True, exist_ok=True)
        text = "# reproduce.py가 만듦. 직접 고치지 않음\n"
        text += yaml.safe_dump(document, allow_unicode=True, sort_keys=False, width=100)
        (directory / "case.yaml").write_text(text, encoding="utf-8")

    def save(
        self,
        directory: Path,
        alert: str,
        texts: dict[str, str],
        hidden: dict[str, str],
        collected_at: datetime | None = None,
    ) -> None:
        if set(texts) != set(self.evidence):
            raise SystemExit(f"증거가 선언과 다름: {sorted(set(texts) ^ set(self.evidence))}")
        self._write_yaml(directory, alert, (collected_at or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        (directory / "evidence").mkdir(exist_ok=True)
        for file, text in texts.items():
            for path, name in hidden.items():
                text = text.replace(path, name)
            (directory / "evidence" / file).write_text(redact(text), encoding="utf-8")
        answer = self.directory / "answer.yaml"
        if directory.resolve() != self.directory.resolve():
            (directory / "answer.yaml").write_bytes(answer.read_bytes())
            (directory / "reproduce.py").write_bytes((self.directory / "reproduce.py").read_bytes())
        print(f"만듦: {directory}", file=sys.stderr)

    def main(self, reproduce) -> None:
        parser = argparse.ArgumentParser()
        parser.add_argument("--out", type=Path, default=self.directory, help="사례를 쓸 폴더")
        parser.add_argument("--declare", action="store_true", help="증거 없이 case.yaml만 씀")
        args = parser.parse_args()
        if args.declare:
            self._write_yaml(args.out, self.alert, "증거 아직 없음")
        else:
            reproduce(self, args.out)


def collector(seconds: float = 120) -> Collector:
    """`record`가 쓰는 수집기를 그대로 씀."""
    # 증거를 모으는 도구의 이름이 증거에 남지 않게 함
    return Collector(Deadline(seconds), application_name="monitoring")


def collected(source: Collector) -> list[str]:
    return [text for _, _, text in source.items]
