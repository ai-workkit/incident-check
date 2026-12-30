"""비밀 값과 개인 정보를 가림. `record`는 가리고 `validate`는 남은 것을 찾음.

정해진 모양만 찾음. 이름, 주소, 사내 식별자는 잡지 못하므로 사람이 확인해야 함.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Iterator
from functools import partial
from typing import Any

MASK = "<가림>"
SENSITIVE_COLUMN = re.compile(
    r"passw|(^|_)pwd|secret|token|credential|api_?key|e_?mail|phone|mobile|address|birth|ssn|card_?(no|num)"
    r"|account_?(no|num)|(first|last|full|real|customer|buyer|recipient|owner)_?name|(^|_)ip$|_addr$",
    re.IGNORECASE,
)
SECRET_KEY = re.compile(
    r"passw|pwd|secret|token|credential|authorization|api[_.-]?key|access[_.-]?key|private[_.-]?key",
    re.IGNORECASE,
)
# 값을 비밀로 보는 키 이름의 끝부분. `키=값`, XML 태그 이름, XML의 <name> 글에 같이 씀
_KEY_WORD = (
    r"(?:password|passwd|pwd|(?<=_)pass|secret|token|api[_.-]?key|access[_.-]?key(?:[_.-]id)?"
    r"|secret[_.-]?(?:access[_.-]?)?key)"
)
# XML 태그. JSON 글 속에서는 닫는 태그가 <\/이름>이고 태그 사이 줄바꿈이 글자 \n일 수 있음
_NS = r"(?:[\w.-]{1,100}:)?"
_TAG_END = r"(?=[\s/>\\])"
_ATTRS = r"(?:\s[^<>]{0,1000})?>"
_GAP = r"(?:\s|\\+[nrt])*"
_SECRET_TAG = rf"{_NS}[\w.-]{{0,100}}?{_KEY_WORD}"
_SECRET_EDGE = re.compile(rf"<(?P<close>\\*/)?(?P<name>{_SECRET_TAG}){_TAG_END}", re.I)
_VALUE_EDGE = re.compile(rf"<(?P<close>\\*/)?(?P<name>{_NS}value){_TAG_END}", re.I)
# 닫는 태그가 없을 때 쓰는 것. JSON 글 속의 글자 \n, \r도 줄바꿈으로 침
_BLANK = re.compile(_GAP)
_LINE_BREAK = re.compile(r"[\r\n]|\\[nr]")
_CLOSING_ONLY = re.compile(r"(?:<\\*/[A-Za-z_][\w.:-]{0,200}\s*>\s*)+(?:[\"'}\],\\][\"'}\],\s\\]*)?")
_KEY_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----")
_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY")


def _luhn(match: re.Match[str]) -> bool:
    digits = [int(c) for c in match[0] if c.isdigit()]
    if not 14 <= len(digits) <= 19:
        return False
    total = sum(d if i % 2 == 0 else (d * 2 - 9 if d > 4 else d * 2) for i, d in enumerate(reversed(digits)))
    return total % 10 == 0


def _always(match: re.Match[str]) -> bool:
    return True


# 값의 끝은 아래 두 함수만 정함. 어디까지가 값인지 분명하지 않으면 줄 끝까지 값으로 침
_NEWLINE = re.compile(r"[\r\n]")
_OPENER = re.compile(r"(?P<slashes>\\*)(?P<quote>[\"'])")
_DOLLAR = re.compile(r"\$(?:[^\W\d]\w*)?\$")
_MASKED = re.compile(r"(?:<가림>|\*{3,})(?=[\r\n]|\Z)")
# 닫는 따옴표 뒤에 올 수 있는 것. 다른 것이 붙어 있으면 값이 아직 안 끝났다고 봄
_AFTER_CLOSE = " \t\r\n,;)}]&|<"
_URL_STOP = re.compile(r"[\r\n]|:(?:\\?/){2}")


def _line_end(text: str, start: int) -> int:
    found = _NEWLINE.search(text, start)
    return found.start() if found else len(text)


def _closes(text: str, after: int, quote: str, slashes: int) -> bool:
    if after >= len(text) or text[after] in _AFTER_CLOSE:
        return True
    if text[after] == "\\":  # 바깥 글의 이스케이프된 따옴표나 줄바꿈
        return text[after + 1 : after + 2] in ('"', "'", "n", "r", "t", "\\")
    # 다른 따옴표는 바깥 글의 끝. 이스케이프된 따옴표로 열었으면 같은 따옴표도 바깥 글의 끝
    return text[after] in "\"'" and (slashes > 0 or text[after] != quote)


def _secret_end(text: str, start: int, sql: bool = False) -> tuple[int, int] | None:
    """`start`에서 시작하는 비밀 값의 범위. 가릴 것이 없으면 None.

    따옴표로 열었으면 같은 따옴표가 앞의 역슬래시 수까지 같게 다시 나오고 그 뒤가 구분자인 곳이 끝.
    그 밖의 모양은 모두 줄 끝(닫히지 않은 달러 따옴표는 글 끝)까지.
    """
    # 달러 따옴표는 SQL에만 있음. 설정 값의 `$a$`는 그냥 글
    dollar = _DOLLAR.match(text, start) if sql else None
    opener = _OPENER.match(text, start)
    if not opener and not dollar:
        if start >= len(text) or text[start] in "\r\n" or _MASKED.match(text, start):
            return None
        return start, _line_end(text, start)
    if dollar:
        begin = dollar.end()
        close = text.find(dollar[0], begin)
        end = len(text) if close < 0 else close
    else:
        assert opener  # noqa: S101
        begin, slashes, quote = opener.end(), len(opener["slashes"]), opener["quote"]
        doubled = "\\" * slashes + quote
        stop = re.compile(rf"[\r\n]|{quote}")
        position = begin
        while True:
            found = stop.search(text, position)
            if not found or found[0] in "\r\n":
                end = found.start() if found else len(text)
                break
            at = found.start()
            position = at + 1
            # 따옴표 둘을 이어 쓰면 값 속의 따옴표 하나. 짝이 어긋나지 않게 역슬래시보다 먼저 봄
            if text.startswith(doubled, position):
                position += len(doubled)
                continue
            count = 0
            while at - count - 1 >= begin and text[at - count - 1] == "\\":
                count += 1
            if count == slashes and _closes(text, position, quote, slashes):
                end = at - slashes
                break
    value = text[begin:end]
    # 이미 가린 값은 다시 세지 않음
    if not value or value == MASK or not value.strip("*"):
        return None
    return begin, end


def _url_end(text: str, start: int) -> tuple[int, int] | None:
    """`://계정:` 뒤의 비밀번호. 비밀번호에 /, @, 공백이 들 수 있어 다음 주소나 줄 끝 앞의 마지막 @까지."""
    stop = _URL_STOP.search(text, start)
    at = text.rfind("@", start, stop.start() if stop else len(text))
    if at <= start or text[start:at] == MASK:
        return None
    return start, at


def _closing_only(text: str, start: int) -> bool:
    found = _LINE_BREAK.search(text, start)
    return bool(_CLOSING_ONLY.fullmatch(text, start, found.start() if found else len(text)))


def _comment_only(line: str) -> bool:
    return line.startswith("<!--") and line.endswith("-->")


def _markup_only(line: str) -> bool:
    """태그, 주석, CDATA 표시로 보이는 줄. 가운데 글은 보지 않아 넓게 잡힘."""
    if line.startswith(MASK) or line.endswith(MASK) or not line.startswith("<"):
        return False
    return line.endswith((">", "<![CDATA[")) or (line.startswith("<!--") and "-->" not in line)


def _goes_on(line: str) -> bool:
    """값이 아직 뒤에 있다고 볼 줄. 한 줄에 다 있는 요소(닫는 태그가 있는 줄)는 값이 있는 줄."""
    return _comment_only(line) or (_markup_only(line) and "</" not in line and "<\\/" not in line)


def _unclosed_end(text: str, start: int) -> tuple[int, int] | None:
    """닫는 태그가 없을 때 가릴 범위. 줄 안에서 값의 시작이나 끝을 추측하지 않고 통째로 가림.

    여는 태그 줄에 글이 있으면 줄 끝까지. 그 줄이 비었거나 태그, 주석, CDATA 표시뿐이면
    다음 비어 있지 않은 줄까지. 그 줄도 표시뿐이면 값이 있는 줄까지 이어 감.
    다음 태그나 글 끝까지 가리면 `<token>`을 언급한 로그 글 뒤의 증거가 모두 사라져 줄 단위로 정함.
    """
    blank = _BLANK.match(text, start)
    assert blank  # noqa: S101
    first = blank.end()
    crossed = _LINE_BREAK.search(blank[0])
    if crossed and _closing_only(text, first):
        return None
    end = _line_end(text, first)
    line = text[first:end].rstrip()
    # 표시 줄이 이어져도 여는 태그마다 끝까지 훑지 않게 줄 수를 제한함
    for _ in range(10):
        if not _goes_on(line):
            break
        following = _BLANK.match(text, end)
        assert following  # noqa: S101
        position = following.end()
        if position >= len(text) or _closing_only(text, position):
            break
        end = _line_end(text, position)
        line = text[position:end].rstrip()
    return first, end


def _xml_end(text: str, start: int, edge: re.Pattern[str]) -> tuple[int, int] | None:
    """여는 태그 뒤의 값. 다음 `edge` 태그가 같은 이름의 닫는 태그면 거기까지(여러 줄, CDATA 포함),
    아니면 닫는 태그가 없는 것으로 보고 `_unclosed_end`를 따름.

    `edge`는 여는 태그도 찾아서, 여는 태그가 많은 긴 글에서도 같은 자리를 거듭 훑지 않음.
    """
    opened = text.rfind("<", 0, start)
    name = edge.match(text, opened)
    assert name  # noqa: S101
    found = edge.search(text, start)
    if found and found["close"] and found["name"].casefold() == name["name"].casefold():
        span: tuple[int, int] | None = (start, found.start())
    else:
        span = _unclosed_end(text, start)
    if not span:
        return None
    value = text[span[0] : span[1]].strip()
    if not value or value == MASK or not value.strip("*"):
        return None
    begin = text.index(value, span[0])
    return begin, begin + len(value)


def _has_body(match: re.Match[str]) -> bool:
    return not match[0].endswith("/>")


def _group(match: re.Match[str]) -> tuple[int, int]:
    return (match.end("keep") if "keep" in match.re.groupindex else match.start()), match.end()


# (이름, 모양, 값의 끝을 찾는 함수, 걸러낼 조건). 끝을 찾는 함수가 있으면 모양은 값 앞까지만 적고,
# 없으면 `keep` 묶음 뒤(없으면 전체)를 가림. 값의 경계를 원문에서 정해야 해서 비밀번호 규칙을 먼저 돌림.
# 긴 한 줄에서 모든 자리를 끝까지 훑지 않게, 반복으로 시작하는 모양은 앞에 (?<!...)를 둠
_Finder = Callable[[str, int], "tuple[int, int] | None"]
_RULES: list[tuple[str, re.Pattern[str], _Finder | None, Callable[[re.Match[str]], bool]]] = [
    (name, re.compile(pattern, flags), finder, check)
    for name, pattern, flags, finder, check in (
        ("개인 키", r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----.*?(-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----|\Z)", re.S, None, _always),
        # <password>값</password>. 태그 이름이 키
        ("비밀 설정", rf"<{_SECRET_TAG}{_TAG_END}{_ATTRS}", re.I, partial(_xml_end, edge=_SECRET_EDGE), _has_body),
        (
            # Hadoop 설정의 <name>키</name><value>값</value>
            "비밀 설정",
            rf"<{_NS}(?P<tag>name|key){_ATTRS}{_GAP}[^<>\s]{{0,200}}?{_KEY_WORD}{_GAP}<\\*/{_NS}(?P=tag)\s*>{_GAP}"
            rf"(?:<(?P<other>description|final){_ATTRS}[^<]{{0,1000}}<\\*/(?P=other)\s*>{_GAP}){{0,2}}"
            rf"<{_NS}value{_ATTRS}",
            re.I,
            partial(_xml_end, edge=_VALUE_EDGE),
            _has_body,
        ),
        ("SQL 비밀번호", r"\bpassword\s+(?:[EeNnBbXx](?=')|[Uu]&(?='))?(?=\\*[\"']|\$(?:[^\W\d]\w*)?\$)", re.I, partial(_secret_end, sql=True), _always),
        (
            # JSON 글 속의 JSON처럼 따옴표 앞에 역슬래시가 붙은 모양도 찾음
            "비밀 설정",
            _KEY_WORD + r"(?:\\*[\"'])?\s*(?:=>|=|:)\s*",
            re.I,
            _secret_end,
            _always,
        ),
        ("비밀 설정", r"--(?:password|passwd|pwd|secret|token|api-?key|client-secret)[ \t]+(?!-)", re.I, _secret_end, _always),
        # mysql -p값. 다음 mysql이나 -p에서 멈춰 긴 줄에서도 한 번만 훑음
        ("비밀 설정", r"\b(?:mysql|mariadb)(?:-?(?:dump|admin))?\b(?:(?!\s-p|mysql|mariadb)[^\r\n])*\s-p(?=[^\s-])", 0, _secret_end, _always),
        ("주소 속 비밀번호", r":(?:\\?/){2}[^\s/:@\"'\\]*:", 0, _url_end, _always),
        ("인증 머리글", r"(?P<keep>\b(?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]{12,}", re.I, None, _always),
        ("인증 머리글", r"(?P<keep>\bauthorization(?:\\*[\"'])?[ \t]*[:=][ \t]*(?:\\*[\"'])?(?:bearer|basic|token|apikey)[ \t]+)(?!<가림>)[^\s\"'\\,]+", re.I, None, _always),
        ("JWT", r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}", 0, None, _always),
        ("접근 키", r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\bgh[pousr]_[A-Za-z0-9]{30,}|\bsk-[A-Za-z0-9_-]{20,}|\bxox[abeoprs]-[A-Za-z0-9-]{10,}|\bxapp-[A-Za-z0-9-]{10,}|\bgithub_pat_[A-Za-z0-9_]{20,}|\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{10,}|\bglpat-[A-Za-z0-9_-]{16,}", 0, None, _always),
        ("전자우편", r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}", 0, None, _always),
        ("주민등록번호", r"(?<!\d)\d{6}-[1-8]\d{6}(?!\d)", 0, None, _always),
        ("전화번호", r"(?<![\d.])(?:\+82[- ]?1[016789]|01[016789])[- ]?\d{3,4}[- ]?\d{4}(?![\d.])", 0, None, _always),
        ("카드 번호", r"(?<![\d.-])[3-6]\d{3}(?:[- ]?\d{2,6}){2,4}(?![\d.-])", 0, None, _luhn),
        ("IP 주소", r"(?<![\d.])(?!127\.0\.0\.1(?!\d))(?!0\.0\.0\.0(?!\d))(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.])", 0, None, _always),
    )
]  # fmt: skip


def _spans(
    text: str, pattern: re.Pattern[str], finder: _Finder | None, check: Callable[[re.Match[str]], bool]
) -> Iterator[tuple[int, int]]:
    """한 규칙이 가릴 범위. 겹치지 않고 앞에서부터."""
    position = 0
    while match := pattern.search(text, position):
        position = max(match.end(), match.start() + 1)
        if not check(match):
            continue
        span = finder(text, match.end()) if finder else _group(match)
        if span:
            yield span
            position = max(position, span[1])


def _orphan_key(text: str) -> int:
    """BEGIN 줄이 잘려 END만 남은 개인 키가 끝나는 자리. 없으면 0."""
    end = _KEY_END.search(text)
    return end.end() if end and not _KEY_BEGIN.search(text, 0, end.start()) else 0


def redact(text: str, literals: Iterable[str] = ()) -> str:
    """`literals`는 접속에 쓴 비밀번호처럼 글자 그대로 지울 값."""
    for literal in sorted(set(literals), key=len, reverse=True):
        if len(literal) >= 3:
            text = text.replace(literal, MASK)
    # 앞이 잘린 키는 어디서 시작했는지 알 수 없어 처음부터 가림
    if orphan := _orphan_key(text):
        text = MASK + text[orphan:]
    for _, pattern, finder, check in _RULES:
        kept, position = [], 0
        for start, end in _spans(text, pattern, finder, check):
            kept += [text[position:start], MASK]
            position = end
        if kept:
            text = "".join(kept) + text[position:]
    return text


def find_secrets(text: str) -> list[tuple[str, int]]:
    """남은 비밀 값의 종류와 줄 번호. 값은 돌려주지 않음."""
    found = []
    if orphan := _orphan_key(text):
        found.append(("개인 키", text.count("\n", 0, orphan) + 1))
    for name, pattern, finder, check in _RULES:
        line, counted = 1, 0
        for start, _ in _spans(text, pattern, finder, check):
            line, counted = line + text.count("\n", counted, start), start
            found.append((name, line))
    return found


# 열 이름을 바꿔 읽으면(`left(query, 60) AS q`) 이름으로는 모르므로 값의 모양도 봄
_STATEMENT_KEY = re.compile(r"query|statement|^sql$", re.IGNORECASE)
_LOOKS_LIKE_SQL = re.compile(
    r"\s*(?:select|insert|update|delete|with|alter|create|drop|copy|merge|grant|set|call|explain|values)\b",
    re.IGNORECASE,
)


def scrub(value: Any, literals: Iterable[str] = (), *, sql: bool = False, depth: int = 0) -> Any:
    """구조가 있는 값을 잎까지 내려가며 가림. 글을 가리는 순서는 여기서만 정함.

    JSON으로 만든 뒤에 가리면 따옴표가 이스케이프돼 키와 값을 알아보지 못해 만들기 전에 가림.
    `sql`은 SQL 글이 들어 있을 수 있는 곳(열이나 그 안의 모든 값).
    """
    literals = tuple(literals)
    if depth > 20:
        return MASK
    if isinstance(value, dict):
        return {
            redact(str(key), literals): MASK
            if SECRET_KEY.search(str(key)) or SENSITIVE_COLUMN.search(str(key))
            else scrub(item, literals, sql=sql or bool(_STATEMENT_KEY.search(str(key))), depth=depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [scrub(item, literals, sql=sql, depth=depth + 1) for item in value]
    if value is None or isinstance(value, bool | int | float):
        return value
    text = str(value)
    if text.lstrip().startswith(("{", "[")):
        try:
            inner = json.loads(text)
        except (ValueError, RecursionError):
            pass
        else:
            return json.dumps(scrub(inner, literals, sql=sql, depth=depth + 1), ensure_ascii=False)
    # 비밀 값 → SQL → 비밀 값. SQL 가림을 먼저 하면 개인 키의 앞뒤 표식이 사라져 본문이 남음
    text = redact(text, literals)
    if sql or _LOOKS_LIKE_SQL.match(text):
        text = redact(mask_sql(text), literals)
    return text


_SQL_TOKEN = re.compile(
    r"(?P<quote>')|(?P<identifier>\")|(?P<line>--)|(?P<block>/\*)"
    r"|(?<![\w$])(?P<dollar>\$(?:[^\W\d]\w*)?\$)"
)
_SQL_STRING = re.compile(r"(?:''|[^'\\])*'")
_SQL_COMMENT_EDGE = re.compile(r"/\*|\*/")


def mask_sql(text: str) -> str:
    """SQL 글의 문자열 값과 주석을 가림. 어디서 끝나는지 분명하지 않으면 그 뒤를 모두 가림.

    pg_stat_activity의 글은 중간에서 잘릴 수 있고, 역슬래시가 있는 문자열은 설정에 따라 끝이 다름.
    """
    kept: list[str] = []
    position = 0
    while match := _SQL_TOKEN.search(text, position):
        kind, start, after = match.lastgroup, match.start(), match.end()
        kept.append(text[position:start])
        if kind == "quote":
            if not (body := _SQL_STRING.match(text, after)):
                return "".join(kept) + f"'{MASK}"
            kept.append(f"'{MASK}'")
            position = body.end()
        elif kind == "dollar":
            close = text.find(match[0], after)
            if close < 0:
                return "".join(kept) + match[0] + MASK
            kept.append(match[0] + MASK + match[0])
            position = close + len(match[0])
        elif kind == "identifier":
            close = text.find('"', after)
            if close < 0:
                return "".join(kept) + f'"{MASK}'
            kept.append(text[start : close + 1])
            position = close + 1
        elif kind == "line":
            newline = text.find("\n", after)
            kept.append(f"--{MASK}")
            position = len(text) if newline < 0 else newline
        else:
            level, position = 1, after
            while level:
                edge = _SQL_COMMENT_EDGE.search(text, position)
                if not edge:
                    return "".join(kept) + f"/*{MASK}"
                level += 1 if edge[0] == "/*" else -1
                position = edge.end()
            kept.append(f"/*{MASK}*/")
    return "".join(kept) + text[position:]
