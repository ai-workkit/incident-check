import os

import pytest
import yaml
from conftest import ANSWER, CASE, EVIDENCE, ROOT, write_case

from incident_check.case import find_cases, load_public
from incident_check.errors import CheckError
from incident_check.redact import find_secrets, redact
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
    """저장소의 사례. 증거가 있는 것은 통과하고 README의 완성 목록과 같음."""
    reports = {d.name: validate(d) for d in find_cases(ROOT / "cases")}
    assert len(reports) == 7
    assert not [p for r in reports.values() for p in r.problems]
    pending = {name for name, r in reports.items() if r.pending}
    readme = (ROOT / "README.md").read_text()
    complete = readme.split("### 바로 돌릴 수 있는 사례")[1].split("###")[0]
    waiting = readme.split("### 증거가 아직 없는 사례")[1].split("##")[0]
    for name in reports:
        assert (name in waiting) == (name in pending), name
        assert (name in complete) == (name not in pending), name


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
