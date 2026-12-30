"""비밀번호를 감싸는 모양과 값의 글자를 섞어, 가린 결과에 값의 어떤 조각도 남지 않는지 봄."""

import json
import random

import pytest

from incident_check.redact import MASK, find_secrets, redact

PIECES = ["\\", "\\\\", "'", '"', "''", "@", ":", "/", "://", " ", "  ", "한글", "암호", "=", ",", ";",
          "&", "|", ")", "}", "<", "$", "$$", "#", "%", "\t", "-", ".", "*", "`"]  # fmt: skip


def value(random_source: random.Random) -> str:
    parts = []
    for number in range(random_source.randint(1, 6)):
        if number == 0 or random_source.random() < 0.5:
            parts.append(f"Zq{number}X")
        parts.append("".join(random_source.choices(PIECES, k=random_source.randint(0, 3))))
    random_source.shuffle(parts)
    return "".join(parts)


def backslash(text: str, quote: str) -> str:
    return text.replace("\\", "\\\\").replace(quote, "\\" + quote)


def nested(text: str, depth: int) -> str:
    for _ in range(depth):
        text = json.dumps({"c": text}, ensure_ascii=False)
    return text


def wrappers(secret: str):
    """(가릴 글, 값 앞에 그대로 남아야 하는 글, 값 뒤의 글)."""
    # 따옴표 없는 값은 따옴표로 시작하지 않아야 따옴표 없는 모양
    bare = (
        secret
        if not secret.lstrip(" \t\\").startswith(("'", '"')) and secret[0] not in " \t"
        else "v" + secret
    )
    if bare.startswith("$$"):
        bare = "v" + bare
    yield "password=", bare, ""
    yield "secret_key: ", bare, " tail"
    double = json.dumps(secret, ensure_ascii=False)[1:-1]
    yield 'password="', double, '" next=1'
    yield "token='", backslash(secret, "'"), "', user='a'"
    yield "PASSWORD '", secret.replace("'", "''"), "' VALID UNTIL 'x'"
    yield "password '", secret.replace("'", "''"), "';"
    yield "password=", "E'" + backslash(secret, "'") + "')", ""  # 모르는 접두어는 줄 끝까지
    yield "password=", "$$" + secret.replace("$", "S") + "$$ done", ""  # 설정의 $$는 따옴표가 아님
    yield 'password="', double, ""  # 닫히지 않음
    yield "PASSWORD '", secret.replace("'", "''"), ""
    yield "token='", secret.replace("'", "''"), "', user='a'"
    yield 'secret="', secret.replace('"', '""'), '";'
    escaped = json.dumps(double, ensure_ascii=False)[1:-1]
    yield 'password=\\"', escaped, '\\" tail'  # JSON 글 속에서 따옴표로 감쌈
    yield "password $$", secret.replace("$", "S"), "$$ done"
    yield "postgresql://app:", secret.replace("://", ":_/"), "@db:5432/shop"


def check(text: str, prefix: str, suffix: str) -> None:
    hidden = redact(text)
    assert hidden.startswith(prefix + MASK), (text, hidden)
    # 남은 것은 원래 뒤에 있던 글의 끝부분뿐이어야 함. 줄 끝까지 가린 경우에는 빈 글
    assert suffix.endswith(hidden[len(prefix + MASK) :]), (text, hidden)
    assert not find_secrets(hidden), (text, hidden, find_secrets(hidden))
    assert redact(hidden) == hidden, (text, hidden)


@pytest.mark.parametrize("seed", range(8))
def test_no_fragment_of_value_remains(seed):
    source = random.Random(seed)
    for _ in range(400):
        secret = value(source)
        for prefix, shown, suffix in wrappers(secret):
            text = prefix + shown + suffix
            assert find_secrets(text), text
            check(text, prefix, suffix)


@pytest.mark.parametrize("seed", range(4))
def test_no_fragment_in_xml(seed):
    source = random.Random(200 + seed)
    for _ in range(400):
        secret = value(source).strip()
        for head, tail in (
            ("<password>", "</password>"),
            ("<name>a.secret.key</name><value>", "</value>"),
        ):
            assert redact(head + secret + tail) == head + MASK + tail, secret
            assert redact(head + secret) == head + MASK, secret


@pytest.mark.parametrize("seed", range(4))
def test_no_fragment_in_nested_json(seed):
    """JSON 글 속의 JSON. 앞부분도 이스케이프되므로 값의 조각만 봄."""
    source = random.Random(100 + seed)
    for _ in range(300):
        secret = value(source)
        chunks = [f"Zq{n}X" for n in range(6) if f"Zq{n}X" in secret]
        for prefix, shown, suffix in wrappers(secret):
            text = nested(prefix + shown + suffix, source.randint(1, 3))
            hidden = redact(text)
            assert not [c for c in chunks if c in hidden], (text, hidden)
            assert not find_secrets(hidden), (text, hidden, find_secrets(hidden))


@pytest.mark.parametrize(
    "text",
    [
        r"PASSWORD 'ab\cd'",
        r"PASSWORD '\abcd'",
        r"password=\abcd",
        r"PASSWORD 'abcd\'",
    ],
)
@pytest.mark.parametrize("depth", [0, 1, 2])
def test_backslash_values(text, depth):
    hidden = redact(nested(text, depth))
    assert "ab" not in hidden and "cd" not in hidden and MASK in hidden
    assert not find_secrets(hidden)


NOTHING = [
    '{"password": "<가림>", "n": 1}', "password=<가림>", "PASSWORD '<가림>'", "password=***", 'token="***" x',
    "password=''", "http://jobmanager:8081/jobs/1", "password for user was rejected",
]  # fmt: skip


@pytest.mark.parametrize("text", NOTHING)
def test_nothing_to_hide(text):
    assert redact(text) == text and not find_secrets(text)
