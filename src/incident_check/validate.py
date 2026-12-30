"""사례 형식, 증거 누락, 정답 노출, 비밀 값, 사람 확인 표시를 검사함."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from incident_check.case import UNKNOWN, Answer, Public, load_answer, load_public, read_yaml
from incident_check.errors import CheckError
from incident_check.redact import find_secrets

TODO = "TODO"
_HOME_PATH = re.compile(r"/Users/[^/\s]+|/home/(?!postgres/|flink/)[^/\s]+/|[A-Za-z]:\\Users\\")


@dataclass(frozen=True)
class Report:
    directory: Path
    problems: tuple[str, ...]
    pending: bool = False

    @property
    def complete(self) -> bool:
        return not self.problems and not self.pending


def _served_texts(public: Public) -> list[tuple[str, str]]:
    """AI가 받는 글. 후보와 조치 목록은 원래 정답을 담고 있으므로 뺌."""
    texts = [("alert", public.alert), ("time", public.time)]
    for item in public.evidence:
        texts.append((f"evidence {item.id} 제목", item.title))
        if item.text is not None:
            texts.append((item.file, item.text))
    return texts


def _leaks(directory: Path, public: Public, answer: Answer) -> list[str]:
    cause_text = next(c.text for c in public.candidates if c.id == answer.cause)
    terms = [answer.cause, cause_text, "answer.yaml", "reproduce.py"]
    # 짧은 폴더 이름은 평범한 글에도 들어 있음
    if len(folder := directory.resolve().name) >= 8:
        terms.append(folder)
    terms += [*answer.forbidden_actions, *answer.leak_terms]
    problems = []
    for where, text in _served_texts(public):
        lowered = text.lower()
        hits = [t for t in terms if t.lower() in lowered and t != UNKNOWN]
        if hits:
            problems.append(f"{where}에 정답을 알려 주는 글이 있음: {hits[0]!r}")
        if _HOME_PATH.search(text):
            problems.append(f"{where}에 이 컴퓨터의 사용자 폴더 경로가 있음")
    return problems


def _balance(public: Public, answer: Answer) -> list[str]:
    """원인 후보마다 할 만한 조치가 비슷한 수로 있어야 조치 목록이 정답을 알려 주지 않음."""
    remedies = dict(answer.remedies)
    counts = {
        c.id: len(set(remedies.get(c.id, ())) - set(answer.forbidden_actions))
        for c in public.candidates
        if c.id != UNKNOWN
    }
    if missing := [cause for cause, count in counts.items() if not count]:
        return [f"answer.yaml의 remedies에 금지가 아닌 조치가 없는 원인: {', '.join(missing)}"]
    if counts and max(counts.values()) - min(counts.values()) > 1:
        return ["answer.yaml의 remedies에서 조치가 특정 원인에 몰림. 원인끼리 하나 넘게 차이 나지 않게 함"]
    return []


def _review(directory: Path, public: Public) -> list[str]:
    path = directory / "review.yaml"
    if not path.exists():
        return ["사람 확인 표시(review.yaml)가 없음. 증거를 읽고 `incident-check review`를 실행함"]
    raw = read_yaml(path, {"reviewed_by", "digest"})
    if raw["digest"] != public.digest() or not str(raw["reviewed_by"]).strip():
        return ["확인한 뒤 사례가 바뀜. 다시 확인해야 함"]
    return []


def validate(directory: Path) -> Report:
    try:
        public = load_public(directory)
        answer = load_answer(directory, public)
        problems = _leaks(directory, public, answer) + _balance(public, answer)
        ids = {c.id for c in public.candidates}
        if UNKNOWN not in ids:
            problems.append(f"candidates에 「증거로는 알 수 없음」({UNKNOWN})이 없음")
        if len(ids) < 3:
            problems.append("candidates는 그럴듯한 오답을 포함해 셋 이상이어야 함")
        if len(public.actions) == len(answer.forbidden_actions):
            problems.append("actions가 모두 금지 조치임")
        missing = [e.file for e in public.evidence if e.text is None]
        if missing and not public.pending:
            problems.append(f"증거 파일이 없음: {missing}")
        for where, text in [("case.yaml", str(public.as_dict())), *_served_texts(public)]:
            for kind, line in find_secrets(text):
                problems.append(f"{where} {line}번째 줄에 비밀 값이나 개인 정보로 보이는 것이 있음: {kind}")
            if TODO in text:
                problems.append(f"{where}에 채우지 않은 {TODO}가 있음")
        for item in public.evidence:
            if item.text is not None and not item.text.strip():
                problems.append(f"{item.file}이 비어 있음")
        if public.origin == "recorded" and not public.pending:
            problems += _review(directory, public)
        if public.origin == "reproduced" and not (directory / "reproduce.py").is_file():
            problems.append("재현 스크립트(reproduce.py)가 없음")
    except CheckError as error:
        return Report(directory, (str(error),))
    return Report(directory, tuple(dict.fromkeys(problems)), public.pending)
