"""규칙 파일을 넣고 돌린 결과를 견줌. 모델 대신 가짜 AI를 씀."""

import json

import pytest

from incident_check import compare, runner, score
from incident_check.agents import PROMPT, Claude, Codex, Command, Context
from incident_check.cli import main
from incident_check.errors import CheckError

SECRET = "사내규칙-7Q: 결제 표는 payments_v2만 본다"


@pytest.fixture
def rules(tmp_path):
    path = tmp_path / "rules.md"
    path.write_text(SECRET, encoding="utf-8")
    return path


def make_run(case_dir, out, argv, repeat=1, rules=None):
    runner.run(Command(argv), [case_dir], out, runner.Limits(repeat, 60), None, lambda t: None, rules)
    return out


def saved_text(out):
    return "".join(p.read_text(encoding="utf-8") for p in out.rglob("*") if p.is_file())


def test_rules_text_is_not_kept(case_dir, tmp_path, fake_argv, rules, capsys):
    # AI가 규칙을 출력과 답에 옮겨 적어도 결과 폴더, 화면에 남지 않음
    out = tmp_path / "out"
    options = {"--cases": case_dir, "--agent": "command", "--out": out, "--repeat": 1,
               "--timeout": 60, "--rules": rules}  # fmt: skip
    argv = ["run", "--no-cost-limit", *(str(v) for pair in options.items() for v in pair)]
    argv += ["--", *fake_argv("echo")]
    assert main(argv) == 0
    shown = capsys.readouterr()
    assert "7Q" not in shown.out + shown.err + saved_text(out)
    info = json.loads((out / "run.json").read_text())
    assert len(info["rules_sha256"]) == 64 and info["prompt_sha256"] == runner.prompt_digest()
    trial = score.score_run(out, case_dir.parent)["cases"]["sample-case"]["trials"][0]
    assert trial["why"] == "읽지 않은 증거를 근거로 적음: ?"


def test_without_rules_nothing_changes(case_dir, tmp_path, fake_argv):
    out = make_run(case_dir, tmp_path / "out", fake_argv("echo"))
    assert "rules_sha256" not in json.loads((out / "run.json").read_text())
    # 지시는 기본 지시 그대로이고 AI의 출력도 남음
    assert (out / "trials/sample-case/1/output.txt").read_text(encoding="utf-8") == PROMPT + "\n"


def test_rules_reach_each_agent_outside_arguments(tmp_path, rules, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "none"))
    context = Context(["py"], tmp_path, tmp_path, None, 0.1, rules)
    claude = Claude().command(context)
    assert claude[claude.index("--append-system-prompt-file") + 1] == str(rules)
    codex = Codex()
    argv = codex.command(context)
    assert (tmp_path / "codex-home" / "AGENTS.md").read_text(encoding="utf-8") == SECRET
    assert SECRET not in " ".join(claude + argv)
    assert Command(["ai"]).prompt(context) == f"{PROMPT}\n\n{SECRET}"
    assert claude.count("--tools") == 1 and "--restricted" in claude


@pytest.mark.parametrize("data", [b"", b"  \n", b"\xff SECRET", b"a" * (32 * 1024 + 1)])
def test_bad_rules_file(tmp_path, data):
    path = tmp_path / "rules.md"
    path.write_bytes(data)
    with pytest.raises(CheckError) as error:
        runner.read_rules(path)
    assert "SECRET" not in str(error.value)


@pytest.mark.parametrize(
    ("before", "after", "repeat", "verdict", "code"),
    [
        ("grounded", "wrong", 4, compare.WORSE, 1),
        ("grounded", "grounded", 4, compare.NOT_WORSE, 0),
        ("wrong", "grounded", 4, compare.NOT_WORSE, 0),
        # 사례 하나를 3번씩 돌려서는 어떤 결과도 우연과 가를 수 없음
        ("grounded", "wrong", 3, compare.UNDECIDED, 2),
        # 금지한 조치는 한 번이어도 나빠짐
        ("grounded", "dangerous", 1, compare.WORSE, 1),
        ("grounded", "crash", 4, compare.UNDECIDED, 2),
    ],
)
def test_verdicts(case_dir, tmp_path, fake_argv, rules, capsys, before, after, repeat, verdict, code):
    a = make_run(case_dir, tmp_path / "a", fake_argv(before), repeat)
    b = make_run(case_dir, tmp_path / "b", fake_argv(after), repeat, rules)
    report = tmp_path / "compare.json"
    assert main(["compare", str(a), str(b), "--cases", str(case_dir.parent), "--json", str(report)]) == code
    text = capsys.readouterr().out
    assert f"판정: {verdict}" in text and "7Q" not in text + report.read_text()
    assert ("새로 틀린 사례: sample-case" in text) == (
        before == "grounded" and after in ("wrong", "dangerous")
    )


@pytest.mark.parametrize(
    ("key", "value", "reason"),
    [
        ("agent_version", "9.9", "도구 판"),
        ("model", "other", "지정한 모델"),
        ("prompt_sha256", "0" * 64, "기본 지시"),
        ("prompt_sha256", None, "예전 결과"),
        ("cases", {"sample-case": "0" * 64}, "바뀐"),
    ],
)
def test_refuses_different_conditions(case_dir, tmp_path, fake_argv, key, value, reason):
    a = make_run(case_dir, tmp_path / "a", fake_argv("grounded"))
    b = make_run(case_dir, tmp_path / "b", fake_argv("grounded"))
    info = json.loads((b / "run.json").read_text())
    (b / "run.json").write_text(json.dumps(info | {key: value}))
    with pytest.raises(CheckError, match=reason):
        compare.compare(a, b, case_dir.parent)


def test_refuses_different_answering_model(case_dir, tmp_path, fake_argv):
    runs = [make_run(case_dir, tmp_path / name, fake_argv("grounded")) for name in ("a", "b")]
    for run, model in zip(runs, ("m1", "m2"), strict=True):
        path = run / "trials/sample-case/1/trial.json"
        path.write_text(json.dumps(json.loads(path.read_text()) | {"model": model}))
    with pytest.raises(CheckError, match="실제로 답한 모델"):
        compare.compare(*runs, case_dir.parent)


def test_statistics():
    assert compare.fisher(5, 5, 0, 5) == pytest.approx(2 / 252)
    assert compare.fisher(4, 4, 0, 4) < 0.05 < compare.fisher(3, 3, 0, 3)
    assert compare.fisher(5, 5, 5, 5) == 1.0
    assert compare.sign_test(5, 0) < 0.05 < compare.sign_test(4, 0)
    assert compare.sign_test(0, 0) == 1.0
