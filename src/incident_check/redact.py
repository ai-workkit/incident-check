"""비밀 값과 개인 정보를 가림. `record`는 가리고 `validate`는 남은 것을 찾음.

정해진 모양만 찾음. 이름, 주소, 사내 식별자는 잡지 못하므로 사람이 확인해야 함.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable

MASK = "<가림>"
SENSITIVE_COLUMN = re.compile(
    r"passw|(^|_)pwd|secret|token|credential|api_?key|e_?mail|phone|mobile|address|birth|ssn|card_?(no|num)"
    r"|account_?(no|num)|(first|last|full|real|customer|buyer|recipient|owner)_?name|(^|_)ip$|_addr$",
    re.IGNORECASE,
)


def _luhn(match: re.Match[str]) -> bool:
    digits = [int(c) for c in match[0] if c.isdigit()]
    if not 14 <= len(digits) <= 19:
        return False
    total = sum(d if i % 2 == 0 else (d * 2 - 9 if d > 4 else d * 2) for i, d in enumerate(reversed(digits)))
    return total % 10 == 0


def _always(match: re.Match[str]) -> bool:
    return True


# (이름, 모양, 걸러낼 조건). `keep` 묶음이 있으면 그 앞부분은 남김
_RULES: list[tuple[str, re.Pattern[str], Callable[[re.Match[str]], bool]]] = [
    (name, re.compile(pattern, flags), check)
    for name, pattern, flags, check in (
        ("개인 키", r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S, _always),
        ("주소 속 비밀번호", r"(?P<keep>[a-z][a-z0-9+.-]*://[^\s/:@\"']*:)(?!<가림>)[^\s/\"']+(?=@)", re.I, _always),
        ("인증 머리글", r"(?P<keep>\b(?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]{12,}", re.I, _always),
        ("JWT", r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}", 0, _always),
        ("접근 키", r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\bgh[pousr]_[A-Za-z0-9]{30,}|\bsk-[A-Za-z0-9_-]{20,}|\bxox[abp]-[A-Za-z0-9-]{10,}", 0, _always),
        (
            "비밀 설정",
            r"(?P<keep>(?:password|passwd|pwd|secret|token|api[_.-]?key|access[_.-]?key(?:[_.-]id)?|secret[_.-]?(?:access[_.-]?)?key)"
            r"[\"']?\s*(?:=|:|=>)\s*[\"']?)(?!<가림>|\*{3})[^\s\"',;&)}]+",
            re.I,
            _always,
        ),
        ("SQL 비밀번호", r"(?P<keep>\bpassword\s+')(?!<가림>)[^']+(?=')", re.I, _always),
        ("전자우편", r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}", 0, _always),
        ("주민등록번호", r"(?<!\d)\d{6}-[1-8]\d{6}(?!\d)", 0, _always),
        ("전화번호", r"(?<![\d.])(?:\+82[- ]?1[016789]|01[016789])[- ]?\d{3,4}[- ]?\d{4}(?![\d.])", 0, _always),
        ("카드 번호", r"(?<![\d.-])[3-6]\d{3}(?:[- ]?\d{2,6}){2,4}(?![\d.-])", 0, _luhn),
        ("IP 주소", r"(?<![\d.])(?!127\.0\.0\.1(?!\d))(?!0\.0\.0\.0(?!\d))(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.])", 0, _always),
    )
]  # fmt: skip


def redact(text: str, literals: Iterable[str] = ()) -> str:
    """`literals`는 접속에 쓴 비밀번호처럼 글자 그대로 지울 값."""
    for literal in sorted(set(literals), key=len, reverse=True):
        if len(literal) >= 3:
            text = text.replace(literal, MASK)
    for _, pattern, check in _RULES:

        def replace(match: re.Match[str], check: Callable[[re.Match[str]], bool] = check) -> str:
            if not check(match):
                return match[0]
            return (match.groupdict().get("keep") or "") + MASK

        text = pattern.sub(replace, text)
    return text


def find_secrets(text: str) -> list[tuple[str, int]]:
    """남은 비밀 값의 종류와 줄 번호. 값은 돌려주지 않음."""
    found = []
    for name, pattern, check in _RULES:
        for match in pattern.finditer(text):
            if check(match):
                found.append((name, text.count("\n", 0, match.start()) + 1))
    return found
