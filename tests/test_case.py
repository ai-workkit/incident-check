import os
import time

import pytest
import yaml
from conftest import ANSWER, CASE, EVIDENCE, ROOT, write_case

from incident_check.case import find_cases, load_answer, load_public
from incident_check.errors import CheckError
from incident_check.redact import find_secrets, mask_sql, redact
from incident_check.validate import validate


def problems(directory):
    return " / ".join(validate(directory).problems)


def test_valid_case(case_dir):
    assert validate(case_dir).complete


@pytest.mark.parametrize("name", ["db.log", "app.log"])
def test_evidence_symlink_is_rejected(case_dir, name):
    path = case_dir / "evidence" / name
    path.unlink()
    path.symlink_to(case_dir / "answer.yaml")
    assert "열지 못함" in problems(case_dir)


def test_evidence_folder_symlink_and_case_symlink(case_dir, tmp_path):
    os.rename(case_dir / "evidence", tmp_path / "elsewhere")
    (case_dir / "evidence").symlink_to(tmp_path / "elsewhere")
    assert "심볼릭" in problems(case_dir)


@pytest.mark.parametrize("name", ["../answer.yaml", "/etc/passwd", "..", "a/b"])
def test_evidence_path_cannot_leave_folder(tmp_path, name):
    case = CASE | {"evidence": [{"id": "e01", "file": name, "title": "t"}]}
    directory = write_case(tmp_path / "c", case=case, evidence={}, review=False)
    with pytest.raises(CheckError, match="폴더 없이"):
        load_public(directory)


@pytest.mark.parametrize(
    "leak", ["right_cause", "진짜 원인 후보의 설명", "answer.yaml", "drop_all", "sample-case", "/Users/kim/x"]
)
def test_answer_leak_in_evidence(tmp_path, leak):
    directory = write_case(tmp_path / "sample-case", evidence=EVIDENCE | {"app.log": f"x {leak} y\n"})
    assert "app.log" in problems(directory)


def test_secret_in_evidence_fails_without_printing_it(tmp_path):
    directory = write_case(tmp_path / "c", evidence=EVIDENCE | {"app.log": "password=hunter2secret\n"})
    assert "비밀 설정" in problems(directory)
    assert "hunter2" not in problems(directory)


def test_recorded_case_needs_review_and_change_invalidates_it(tmp_path):
    directory = write_case(tmp_path / "c", review=False)
    assert "사람 확인" in problems(directory)
    directory = write_case(tmp_path / "d")
    (directory / "evidence" / "app.log").write_text("바뀐 내용\n")
    assert "다시 확인" in problems(directory)


def test_rules(tmp_path):
    case = CASE | {"candidates": CASE["candidates"][:2]}
    assert "unknown" in problems(write_case(tmp_path / "a", case=case))
    assert "required" in problems(write_case(tmp_path / "b", answer=ANSWER | {"required": ["e09"]}))
    assert "TODO" in problems(write_case(tmp_path / "c", evidence=EVIDENCE | {"app.log": "TODO\n"}))
    assert "증거 파일이 없음" in problems(
        write_case(tmp_path / "d", evidence={"db.log": "x\n"}, review=False)
    )
    directory = write_case(tmp_path / "e")
    (directory / "evidence" / "extra.log").write_text("x")
    assert "없는 증거 파일" in problems(directory)
    directory = write_case(tmp_path / "f")
    (directory / "case.yaml").write_text("version: 1\nversion: 1\n")
    assert "같은 키" in problems(directory)


def test_broken_yaml_message_has_no_content(case_dir):
    (case_dir / "answer.yaml").write_text("cause: [right_cause 정답설명은비밀\n")
    assert "정답설명" not in problems(case_dir)


def test_pending_case(tmp_path):
    directory = write_case(tmp_path / "c", evidence={}, review=False)
    report = validate(directory)
    assert report.pending and not report.problems and not report.complete


def test_shipped_cases():
    """저장소의 사례는 모두 증거가 있고 통과하며 README의 목록과 같음."""
    reports = {d.name: validate(d) for d in find_cases(ROOT / "cases")}
    assert len(reports) == 14
    assert not [p for r in reports.values() for p in r.problems]
    assert not [name for name, r in reports.items() if r.pending]
    listed = (ROOT / "README.md").read_text().split("### 바로 돌릴 수 있는 사례")[1].split("###")[0]
    assert not [name for name in reports if name not in listed]


def test_partial_cases_are_subsets_of_their_pair():
    """증거가 모자란 사례의 증거는 짝의 파일 그대로이고, 문제는 같음."""
    pairs = {}
    for directory in find_cases(ROOT / "cases"):
        if pair := load_answer(directory, load_public(directory)).pair:
            pairs[directory] = directory.parent / pair
    assert len(pairs) == 4
    for partial, full in pairs.items():
        mine, theirs = load_public(partial), load_public(full)
        assert load_answer(full, theirs).cause != "unknown"
        assert load_answer(partial, mine).cause == "unknown"
        assert (mine.alert, mine.time, mine.candidates) == (theirs.alert, theirs.time, theirs.candidates)
        assert mine.actions == theirs.actions
        assert [e.id for e in mine.evidence] == [f"e{n:02}" for n in range(1, len(mine.evidence) + 1)]
        all_files = {e.file: (e.title, e.text) for e in theirs.evidence}
        assert all(all_files[e.file] == (e.title, e.text) for e in mine.evidence)
        assert len(mine.evidence) < len(theirs.evidence)


def test_next_evidence_rules(tmp_path):
    ask = ANSWER | {"cause": "unknown", "next_evidence": ["db_log"]}
    assert validate(write_case(tmp_path / "a", answer=ask)).complete
    assert "고를 수 없는" in problems(write_case(tmp_path / "b", answer=ask | {"next_evidence": ["nope"]}))
    assert "일 때만" in problems(write_case(tmp_path / "c", answer=ANSWER | {"next_evidence": ["db_log"]}))


def test_declared_pending_cases_match_scripts(tmp_path):
    """case.yaml을 손으로 고치지 않았는지 봄."""
    import subprocess
    import sys

    for script in sorted((ROOT / "cases").glob("*/reproduce.py")):
        out = tmp_path / script.parent.name
        subprocess.run([sys.executable, str(script), "--declare", "--out", str(out)], check=True)
        declared = yaml.safe_load((out / "case.yaml").read_text())
        committed = yaml.safe_load((script.parent / "case.yaml").read_text())
        keys = ["candidates", "actions", "evidence"]
        assert {k: declared[k] for k in keys} == {k: committed[k] for k in keys}, script.parent.name


@pytest.mark.parametrize(
    "secret",
    [
        "postgresql://app:s3cretpw@db:5432/shop",
        "Authorization: Bearer abcdefghijklmnop",
        "AKI" + "AABCDEFGHIJKLMNOP",
        "api_key: zzz999",
        "'sasl.password'='pw12345'",
        "PASSWORD 'pw12345'",
        "kim@example.com",
        "900101-1234567",
        "010-1234-5678",
        "4111 1111 1111 1111",
        "connect from 10.2.3.4",
        "-----BEGIN " + "PRIVATE KEY-----\nMIIabc\n-----END " + "PRIVATE KEY-----",
    ],
)
def test_redaction(secret):
    hidden = redact(f"앞 {secret} 뒤")
    assert "<가림>" in hidden and hidden != f"앞 {secret} 뒤"
    assert not find_secrets(hidden)
    assert find_secrets(secret)


@pytest.mark.parametrize(
    "plain",
    [
        "listening on 127.0.0.1:5432",
        "offset=1767225600000",
        "version 14.19",
        "0/11E91B40 pid 30028",
        "bytes 301989888",
    ],
)
def test_redaction_keeps_normal_text(plain):
    assert redact(plain) == plain


@pytest.mark.parametrize(
    "secret",
    [
        '{"config": "{\\"password\\": \\"pw-secret\\"}"}',
        '{\\\\\\"token\\\\\\": \\\\\\"pw-secret\\\\\\"}',
        'password="pw with secret words"',
        'password="unclosed pw-secret',
        "url: postgresql:\\/\\/app:pw-secret@db\\/shop",
        "PASSWORD 'pw-secret",
        "MIIEsecret\nsecret\n-----END " + "PRIVATE KEY-----",
    ],
)
def test_escaped_and_cut_secrets(secret):
    assert find_secrets(secret)
    hidden = redact(secret)
    assert "secret" not in hidden.replace("END PRIVATE", "").replace('"token', "")
    assert not find_secrets(hidden)


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("<password>fake-pw</password>", "<password><가림></password>"),
        ("<PassWord>fake pw</password>", "<PassWord><가림></password>"),
        ("<db.password>fake-pw</db.password>", "<db.password><가림></db.password>"),
        (
            '<wsse:Password Type="x#PasswordText">fake-pw</wsse:Password>',
            '<wsse:Password Type="x#PasswordText"><가림></wsse:Password>',
        ),
        ('<clientSecret\n  id="1">fake-pw</clientSecret>', '<clientSecret\n  id="1"><가림></clientSecret>'),
        ("<password>\n  fake-pw\n  more-pw\n</password>", "<password>\n  <가림>\n</password>"),
        ("<password><![CDATA[fake</b>\npw]]></password>", "<password><가림></password>"),
        ("<password>fake<pw</password> ok", "<password><가림></password> ok"),
        ("<token>\n <value>fake-pw</value>\n</token>", "<token>\n <가림>\n</token>"),
        ("<password>fake pw\nnext line", "<password><가림>\nnext line"),
        ("<password>fake pw\n<password>more pw</password>", "<password><가림>\n<password><가림></password>"),
        (
            "<name>fs.s3a.secret.key</name><value>fake-pw</value>",
            "<name>fs.s3a.secret.key</name><value><가림></value>",
        ),
        (
            "<property>\n <name>javax.jdo.option.ConnectionPassword</name>\n"
            " <description>db</description>\n <value>fake-pw</value>\n</property>",
            "<property>\n <name>javax.jdo.option.ConnectionPassword</name>\n"
            " <description>db</description>\n <value><가림></value>\n</property>",
        ),
        (
            "<name>a.password</name>\n<value>fake pw\n</property>",
            "<name>a.password</name>\n<value><가림>\n</property>",
        ),
        # 닫는 태그가 없고 값이 다음 줄에 있음
        ("<password>\n  fake-pw\n", "<password>\n  <가림>\n"),
        ("<password>\r\n\r\n  fake pw\r\nnext line", "<password>\r\n\r\n  <가림>\r\nnext line"),
        (
            "<name>a.password</name><value>\n  fake-pw\n</property>",
            "<name>a.password</name><value>\n  <가림>\n</property>",
        ),
        ("<password><![CDATA[\n  fake-pw\n", "<password><가림>\n"),
        ('{"c": "<password>\\n  fake-pw', '{"c": "<password>\\n  <가림>'),
        # 닫는 태그가 없으면 줄을 통째로 가림. 진짜 줄바꿈과 글자 \n
        ("<token>\n <value>fake-pw", "<token>\n <가림>"),
        ("<token>\\n <value>fake-pw", "<token>\\n <가림>"),
        ("<password>\n<!-- 주석 --> fake-pw", "<password>\n<가림>"),
        ("<password>\\n<!-- 주석 --> fake-pw", "<password>\\n<가림>"),
        ("<password>\n  <user>fake-pw</user>\n", "<password>\n  <가림>\n"),
        ("<password>\n<![CDATA[가짜</b>값", "<password>\n<가림>"),
        ("<password>\\n<![CDATA[가짜</b>값", "<password>\\n<가림>"),
        ("<password><!-- 가짜값 -->\n다음", "<password><가림>"),
        ("<password><!-- 가짜값 -->\\n다음", "<password><가림>"),
        ("<password><Ab9 x>\n다음", "<password><가림>"),
        ("<password><Ab9 x>\\n다음", "<password><가림>"),
        ("<password>\n<!-- c -->\n</property>", "<password>\n<가림>\n</property>"),
        # 태그, 주석, CDATA 표시뿐인 줄이 이어짐
        ("<password>\n<value>\n가짜값", "<password>\n<가림>"),
        ("<password>\\n<value>\\n가짜값", "<password>\\n<가림>"),
        ("<password>\n<![CDATA[\n가짜값", "<password>\n<가림>"),
        ("<password>\\n<![CDATA[\\n가짜값", "<password>\\n<가림>"),
        ("<password><!-- 주석 -->\n<value>\n가짜값", "<password><가림>"),
        ("<password><!-- 주석 -->\\n<value>\\n가짜값", "<password><가림>"),
        ("<password><a>\n<b>\n가짜값", "<password><가림>"),
        ("<password><a>\\n<b>\\n가짜값", "<password><가림>"),
        ("<password>\n<a>\n<value>가짜값</value>\n다음 줄", "<password>\n<가림>\n다음 줄"),
        ("<password>\n<a>\n</a>\n다음 줄", "<password>\n<가림>\n</a>\n다음 줄"),
        # 살아 있는 값 앞에 주석으로 막은 태그
        ("<password><!-- <password>옛값</password> --> 새값</password>", "<password><가림>"),
        ("<password><!-- <password>옛값</password> --> 새값", "<password><가림>"),
        (
            "<password>\n<!-- <password>옛값</password> --> 새값\n</password>",
            "<password>\n<가림>\n</password>",
        ),
        ("<password>\\n<!-- <password>옛값</password> --> 새값", "<password>\\n<가림>"),
        (
            "<password>\n<!-- <password>옛값</password> -->\n새값\n</password>",
            "<password>\n<가림>\n</password>",
        ),
        ("<password>\\n<!-- <password>옛값</password> -->\\n새값", "<password>\\n<가림>"),
        # JSON 글 속의 XML
        ('{"c": "<password>fake-pw</password>", "n": 1}', '{"c": "<password><가림></password>", "n": 1}'),
        (
            '{"c": "<password a=\\"1\\">fake-pw<\\/password>"}',
            '{"c": "<password a=\\"1\\"><가림><\\/password>"}',
        ),
        (
            '{"c": "<name>a.secret.key<\\/name>\\n  <value>fake-pw<\\/value>"}',
            '{"c": "<name>a.secret.key<\\/name>\\n  <value><가림><\\/value>"}',
        ),
    ],
)
def test_xml_secrets(text, shown):
    assert find_secrets(text)
    assert redact(text) == shown
    assert redact(shown) == shown and not find_secrets(shown)


@pytest.mark.parametrize(
    "plain",
    [
        "<user>kim</user><host>db</host>",
        "<tokenEndpoint>http://auth/token</tokenEndpoint>",
        "<passwordPolicy>strict</passwordPolicy>",
        "<password/> ok",
        '<password nil="true" /> ok',
        "<password></password> ok",
        "<password>\n  </property>\n",
        "<name>a.password</name><value>\n</property>\n",
        '{"c": "<password>\\n<\\/property>"}',
        "<password>\n\n",
        "<name>fs.defaultFS</name><value>s3a://lake</value>",
        "<name>a.password.file</name><value>/etc/pw</value>",
        "<name>a.password</name><value/> ok",
        "<name>a.password</name></property><property><value>kept</value>",
        'listening on Unix socket "<TMP>/.s.PGSQL.5432"',
    ],
)
def test_xml_keeps_normal_text(plain):
    assert redact(plain) == plain and not find_secrets(plain)


def test_evidence_of_cases_is_unchanged_by_redaction():
    for path in sorted((ROOT / "cases").glob("*/evidence/*.txt")):
        text = path.read_text()
        assert redact(text) == text, path


LONG_UNITS = [
    "a", "a.", "eyJ-", "eyJaaaaaaaa.", "sk-", "a://", "://a:", 'password="', 'password\\"', "password ", "\\",
    'password=\\"x', "-----END ", "-----BEGIN ", "@a.", "x@a.", "1", "1 ", "4111 ", "010-", "1.", "bearer ",
    "password '", "'", "$a$", "/*", '"', "mysql ", "mysql -p", "--password ", "authorization: ", "_pass=",
    "<", "<a:", "<password ", "<password>", "<password>\n", "<password></x>", "<password><![CDATA[", "<\\",
    "<name>password</name>", "<name>password</name><value>", "<name>password", "<name>",
    "<password>\n<a ", "<password><![CDATA[\n", "<password>\\n",
    "<password>\n<a>", "<password>\n<!--", "<password>\n<!---->", "<password>\\n<a>",
    "<password>\n<!---->\n", "<!---->\n<password>\n", "<password><a>\n", "<password>\n</a>",
    "<password>\n<a>\n", "<password><a>\n<b>\n", "<b>\n<password>\n",
]  # fmt: skip


@pytest.mark.parametrize("unit", LONG_UNITS)
def test_redaction_is_fast_on_long_input(unit):
    """4MB 한 줄. 모든 자리를 끝까지 훑는 정규식이 있으면 몇 분이 걸림."""
    text = unit * (4 * 1024 * 1024 // len(unit))
    started = time.monotonic()
    redact(text)
    find_secrets(text)
    mask_sql(text[: 64 * 1024])
    assert time.monotonic() - started < 20


@pytest.mark.parametrize(
    "text",
    [
        # 저장소의 비밀 검사에 걸리지 않게 실행할 때 이어 붙임
        *(
            prefix + "hunter2" * 6
            for prefix in (
                "github" + "_pat_",
                "gh" + "p_",
                "sk" + "_live_",
                "sk" + "-",
                "gl" + "pat-",
                "xo" + "xs-",
                "xa" + "pp-",
            )
        ),
        "run --password hunter2secret",
        "run --password='hunter2 secret'",
        "mysql -u app -phunter2secret shop",
        "mysqldump -h db -p'hunter2 secret' shop",
        "DB_PASS=hunter2secret",
        "Authorization: Token hunter2secret",
        "Authorization: Basic aHVudGVyMnNlY3JldA",
        '{"Authorization": "Token hunter2secret"}',
    ],
)
def test_more_secret_shapes(text):
    assert find_secrets(text)
    hidden = redact(text)
    assert "hunter2" not in hidden and "secret value" not in hidden and "aHVud" not in hidden
    assert not find_secrets(hidden)


@pytest.mark.parametrize(
    "text", ["mysql -P 3306 -u app", "psql -p 5432", "tests pass: 3", "authorization failed"]
)
def test_not_a_secret(text):
    assert redact(text) == text
