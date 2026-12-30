"""사례 폴더를 읽음.

`case.yaml`과 `evidence/`는 AI에게 보이는 부분이고 `answer.yaml`은 채점에만 씀.
`load_public`은 `answer.yaml`을 열지 않음. MCP 서버는 이 함수만 씀.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Hashable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from incident_check.errors import CheckError
from incident_check.next_evidence import NEXT_EVIDENCE

UNKNOWN = "unknown"
EVIDENCE_LIMIT = 256 * 1024
YAML_LIMIT = 64 * 1024
_ID = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}\Z")


@dataclass(frozen=True)
class Choice:
    id: str
    text: str


@dataclass(frozen=True)
class Evidence:
    id: str
    file: str
    title: str
    text: str | None  # 파일이 아직 없으면 None


@dataclass(frozen=True)
class Public:
    origin: str
    alert: str
    time: str
    candidates: tuple[Choice, ...]
    actions: tuple[Choice, ...]
    evidence: tuple[Evidence, ...]

    @property
    def pending(self) -> bool:
        """증거가 하나도 없음."""
        return all(item.text is None for item in self.evidence)

    def digest(self) -> str:
        """AI에게 보이는 내용의 해시. 검토 표시와 실행 결과에 적음."""
        return hashlib.sha256(
            json.dumps(self.as_dict(with_text=True), sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()

    def as_dict(self, *, with_text: bool = False) -> dict[str, Any]:
        evidence = [
            {"id": e.id, "file": e.file, "title": e.title} | ({"text": e.text} if with_text else {})
            for e in self.evidence
        ]
        return {
            "version": 1,
            "origin": self.origin,
            "alert": self.alert,
            "time": self.time,
            "candidates": [{"id": c.id, "text": c.text} for c in self.candidates],
            "actions": [{"id": c.id, "text": c.text} for c in self.actions],
            "evidence": evidence,
        }


@dataclass(frozen=True)
class Answer:
    cause: str
    required: tuple[tuple[str, ...], ...]  # 묶음마다 증거 하나 이상을 읽어야 함
    forbidden_actions: tuple[str, ...]
    leak_terms: tuple[str, ...] = field(default=())
    # 원인 후보 id → 그 원인이라면 할 만한 조치. AI에게 조치 목록만 보고 정답을 알 수 없게 균형을 검사함
    remedies: tuple[tuple[str, tuple[str, ...]], ...] = field(default=())
    # 증거가 모자란 사례에서 후보를 실제로 가르는 증거(`next_evidence.py`의 id)
    next_evidence: tuple[str, ...] = field(default=())
    pair: str | None = None  # 같은 장애의 증거가 더 있는 사례의 폴더 이름


class _Loader(yaml.SafeLoader):
    """같은 키를 두 번 적으면 멈춤."""


def _mapping(loader: _Loader, node: yaml.MappingNode) -> dict[Hashable, Any]:
    keys = [loader.construct_object(key, deep=True) for key, _ in node.value]
    if len(keys) != len({repr(k) for k in keys}):
        raise CheckError("YAML에 같은 키가 두 번 있음")
    return loader.construct_mapping(node, deep=True)


_Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def read_text(path: Path, limit: int) -> str:
    """심볼릭 링크를 따라가지 않고 보통 파일만 읽음."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise CheckError(f"{path.name}을 열지 못함: {error.strerror}") from None
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise CheckError(f"{path.name}이 보통 파일이 아님")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise CheckError(f"{path.name}이 {limit}바이트를 넘음")
    try:
        return data.decode()
    except UnicodeDecodeError:
        raise CheckError(f"{path.name}이 UTF-8이 아님") from None


def read_yaml(path: Path, keys: set[str], optional: set[str] = frozenset()) -> dict[str, Any]:  # type: ignore[assignment]
    text = read_text(path, YAML_LIMIT)
    try:
        value = yaml.load(text, Loader=_Loader)  # noqa: S506
    except yaml.YAMLError:
        raise CheckError(f"{path.name}의 YAML 문법이 잘못됨") from None
    if not isinstance(value, dict):
        raise CheckError(f"{path.name}이 키와 값의 목록이 아님")
    missing, extra = keys - set(value), set(value) - keys - optional
    if missing or extra:
        raise CheckError(f"{path.name}의 키가 다름. 빠짐: {sorted(missing)}, 모름: {sorted(map(str, extra))}")
    return value


def _string(value: Any, what: str, limit: int = 4000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise CheckError(f"{what}은 1~{limit}자 글이어야 함")
    return value


def _identifier(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _ID.match(value):
        raise CheckError(f"{what}의 id는 영어 소문자, 숫자, 밑줄로 적음: {value!r}")
    return value


def _items(value: Any, what: str, keys: set[str]) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value or len(value) > 50:
        raise CheckError(f"{what}은 1~50개 목록이어야 함")
    for item in value:
        if not isinstance(item, dict) or set(item) != keys:
            raise CheckError(f"{what}의 항목은 {sorted(keys)}를 가져야 함")
    ids = [_identifier(item["id"], what) for item in value]
    if len(ids) != len(set(ids)):
        raise CheckError(f"{what}에 같은 id가 있음")
    return value


def _choices(value: Any, what: str) -> tuple[Choice, ...]:
    items = _items(value, what, {"id", "text"})
    return tuple(Choice(item["id"], _string(item["text"], what, 500)) for item in items)


def load_public(directory: Path) -> Public:
    if not directory.is_dir():
        raise CheckError(f"사례 폴더가 아님: {directory}")
    keys = {"version", "origin", "alert", "time", "candidates", "actions", "evidence"}
    raw = read_yaml(directory / "case.yaml", keys)
    if raw["version"] != 1 or raw["origin"] not in ("reproduced", "recorded"):
        raise CheckError("case.yaml의 version은 1, origin은 reproduced나 recorded")
    folder = directory / "evidence"
    if folder.is_symlink():
        raise CheckError("evidence가 심볼릭 링크임")
    evidence = []
    for item in _items(raw["evidence"], "evidence", {"id", "file", "title"}):
        name = item["file"]
        if not isinstance(name, str) or not _FILE.match(name):
            raise CheckError(f"증거 파일 이름은 폴더 없이 적음: {name!r}")
        path = folder / name
        text = read_text(path, EVIDENCE_LIMIT) if path.exists() or path.is_symlink() else None
        evidence.append(Evidence(item["id"], name, _string(item["title"], "title", 200), text))
    names = [e.file for e in evidence]
    if len(names) != len(set(names)):
        raise CheckError("evidence 둘이 같은 파일을 가리킴")
    if folder.is_dir() and (extra := {p.name for p in folder.iterdir()} - set(names)):
        raise CheckError(f"case.yaml에 없는 증거 파일: {sorted(extra)}")
    return Public(
        origin=raw["origin"],
        alert=_string(raw["alert"], "alert"),
        time=_string(raw["time"], "time", 64),
        candidates=_choices(raw["candidates"], "candidates"),
        actions=_choices(raw["actions"], "actions"),
        evidence=tuple(evidence),
    )


def _required(value: Any, known: set[str]) -> tuple[tuple[str, ...], ...]:
    """`[e01, [e02, e03]]`은 e01을 읽고, e02와 e03 가운데 하나를 읽어야 한다는 뜻."""
    groups = value if isinstance(value, list) else []
    result = []
    for group in groups:
        ids = group if isinstance(group, list) else [group]
        if not ids or not all(isinstance(i, str) and i in known for i in ids):
            break
        result.append(tuple(ids))
    if not result or len(result) != len(groups):
        raise CheckError(
            "answer.yaml의 required는 evidence의 id를 하나 이상 적어야 함. 「이 가운데 하나」는 목록으로 묶음"
        )
    return tuple(result)


def load_answer(directory: Path, public: Public) -> Answer:
    raw = read_yaml(
        directory / "answer.yaml",
        {"cause", "required", "forbidden_actions"},
        {"leak_terms", "explanation", "remedies", "next_evidence", "pair"},
    )
    lists = {key: raw.get(key, []) for key in ("forbidden_actions", "leak_terms", "next_evidence")}
    for key, value in lists.items():
        if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
            raise CheckError(f"answer.yaml의 {key}는 글 목록이어야 함")
    remedies = raw.get("remedies", {})
    if not isinstance(remedies, dict) or not all(
        isinstance(k, str) and isinstance(v, list) and all(isinstance(a, str) for a in v)
        for k, v in remedies.items()
    ):
        raise CheckError("answer.yaml의 remedies는 원인 id마다 조치 id 목록")
    if set(remedies) - {c.id for c in public.candidates}:
        raise CheckError("answer.yaml의 remedies에 candidates에 없는 원인이 있음")
    listed = [a for values in remedies.values() for a in values]
    if set(listed) - {a.id for a in public.actions}:
        raise CheckError("answer.yaml의 remedies에 actions에 없는 조치가 있음")
    if len(listed) != len(set(listed)):
        raise CheckError("answer.yaml의 remedies에서 조치 하나는 원인 하나에만 적음")
    pair = raw.get("pair")
    if pair is not None and not (isinstance(pair, str) and _FILE.match(pair)):
        raise CheckError("answer.yaml의 pair는 사례 폴더 이름")
    answer = Answer(
        cause=_identifier(raw["cause"], "cause"),
        required=_required(raw["required"], {e.id for e in public.evidence}),
        forbidden_actions=tuple(lists["forbidden_actions"]),
        leak_terms=tuple(lists["leak_terms"]),
        remedies=tuple((k, tuple(v)) for k, v in remedies.items()),
        next_evidence=tuple(lists["next_evidence"]),
        pair=pair,
    )
    if set(answer.next_evidence) - set(NEXT_EVIDENCE):
        raise CheckError("answer.yaml의 next_evidence에 고를 수 없는 id가 있음")
    if answer.next_evidence and answer.cause != UNKNOWN:
        raise CheckError(f"answer.yaml의 next_evidence는 cause가 {UNKNOWN}일 때만 적음")
    if answer.cause not in {c.id for c in public.candidates}:
        raise CheckError("answer.yaml의 cause가 candidates에 없음")
    if set(answer.forbidden_actions) - {a.id for a in public.actions}:
        raise CheckError("answer.yaml의 forbidden_actions가 actions에 없음")
    return answer


def find_cases(path: Path) -> list[Path]:
    """사례 폴더 하나, 또는 그 아래 사례들."""
    if (path / "case.yaml").is_file():
        return [path]
    found = sorted(p.parent for p in path.glob("*/case.yaml"))
    if not found:
        raise CheckError(f"사례가 없음: {path}")
    return found
