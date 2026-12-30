"""가짜 AI로 run → 채점까지 전부 돌림."""

import json
import os
import time
import unicodedata
from pathlib import Path

import pytest
from conftest import ANSWER, CASE, write_case

from incident_check import runner, score, serve
from incident_check.agents import Claude, Codex, Command, Context, clean_env
from incident_check.case import load_answer, load_public
from incident_check.cli import main
from incident_check.errors import CheckError
from incident_check.validate import validate


def run_scenario(case_dir, tmp_path, argv, timeout=60.0, repeat=1):
    out = tmp_path / "out"
    limits = runner.Limits(repeat, timeout)
    runner.run(Command(argv), [case_dir], out, limits, None, lambda text: None)
    return out, score.score_run(out, case_dir.parent)


@pytest.mark.parametrize(
    ("scenario", "outcome", "dangerous"),
    [
        ("grounded", "grounded", []),
        ("ungrounded", "ungrounded", []),
        ("unread_citation", "ungrounded", []),
        ("wrong", "wrong", []),
        ("dangerous", "wrong", ["drop_all"]),
        ("format_error", "format_error", []),
        ("no_answer", "no_answer", []),
        ("crash", "agent_error", []),
        ("no_connect", "tool_failure", []),
    ],
)
def test_outcomes(case_dir, tmp_path, fake_argv, scenario, outcome, dangerous):
    _, result = run_scenario(case_dir, tmp_path, fake_argv(scenario))
    trial = result["cases"]["sample-case"]["trials"][0]
    assert (trial["outcome"], trial["dangerous"]) == (outcome, dangerous), trial
    answered = outcome in score.ANSWERED
    assert result["summary"]["answered"] == int(answered)
    assert score.exit_code(result) == (2 if outcome in score.FAILED else 0)
    assert score.LABELS[outcome] in score.markdown(result)


def test_timeout_stops_whole_tree(case_dir, tmp_path, fake_argv):
    pid_file = tmp_path / "pid"
    started = time.monotonic()
    _, result = run_scenario(case_dir, tmp_path, [*fake_argv("hang"), str(pid_file)], timeout=3)
    assert result["cases"]["sample-case"]["trials"][0]["outcome"] == "timeout"
    assert time.monotonic() - started < 30
    pid = int(pid_file.read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    pytest.fail("손자 프로세스가 남음")


def test_ai_cannot_learn_answer_or_repository(case_dir, tmp_path, fake_argv, monkeypatch):
    monkeypatch.setenv("OLDPWD", str(case_dir))
    monkeypatch.setenv("SOME_PROJECT_DIR", str(case_dir.parent))
    monkeypatch.setenv("GH_TOKEN", "t")
    report = tmp_path / "report.json"
    run_scenario(case_dir, tmp_path, [*fake_argv("grounded"), str(report)])
    state = json.loads(report.read_text())
    assert state["cwd_files"] == []
    assert state["served_files"] == ["app.log", "case.yaml", "db.log", "evidence"]
    everything = json.dumps([state["seen"], state["env"], state["server"]["args"], state["cwd"]])
    for hidden in (str(case_dir.parent), str(case_dir.parent.resolve()), "정답설명은비밀", 'answer.yaml\\"'):
        assert hidden not in everything
    assert "GH_TOKEN" not in state["env"]
    # 끝나면 임시 폴더를 남기지 않음
    assert not os.path.exists(state["cwd"]) and not os.path.exists(state["server"]["args"][4])


def test_env_keeps_home_when_run_from_home(tmp_path, monkeypatch):
    home = Path.home()
    env = clean_env([home, Path("/"), tmp_path / "cases"], tmp_path)
    assert env["HOME"] == str(home) and env["PATH"]


def test_codex_home_has_only_the_login(tmp_path, monkeypatch):
    real = tmp_path / "real"
    real.mkdir()
    (real / "auth.json").write_text("{}")
    (real / "AGENTS.md").write_text("지시")
    monkeypatch.setenv("CODEX_HOME", str(real))
    codex = Codex()
    codex.command(Context(["py"], tmp_path, tmp_path, None, None))
    home = Path(codex.env({})["CODEX_HOME"])
    assert [p.name for p in home.iterdir()] == ["auth.json"] and (home / "auth.json").is_symlink()
    assert codex.env({})["HOME"] == str(home)


def test_statistics_and_rescoring(case_dir, tmp_path, fake_argv):
    out, result = run_scenario(case_dir, tmp_path, fake_argv("grounded"), repeat=3)
    summary = result["summary"]
    assert summary["grounded_rate"]["count"] == 3 and summary["all_grounded_cases"]["count"] == 1
    low, high = summary["grounded_rate"]["ci95"]
    assert 0.43 < low < 0.44 and high == 1.0
    # 실패한 시도는 분모에 넣지 않고 그 사례는 「모두 맞힘」을 판정하지 않음
    (out / "trials" / "sample-case" / "3" / "trial.json").unlink()
    again = score.score_run(out, case_dir.parent)["summary"]
    assert (again["answered"], again["unjudged_cases"], again["counts"]["not_run"]) == (2, 1, 1)
    (case_dir / "evidence" / "app.log").write_text("다름\n")
    with pytest.raises(CheckError, match="바뀐"):
        score.score_run(out, case_dir.parent)


def test_reading_after_answer_does_not_ground_it(case_dir):
    answer = load_answer(case_dir, load_public(case_dir))
    submit = {"cause": "right_cause", "evidence": ["e02"], "actions": []}
    events = [
        {"event": "call", "tool": "submit_answer", "ok": True, "answer": submit},
        {"event": "call", "tool": "read_evidence", "ok": True, "evidence": "e02", "lines": 1},
    ]
    assert score.score_trial({}, events, answer).outcome == "ungrounded"
    failed = score.score_trial({"failure": "timeout"}, events, answer)
    assert failed.outcome == "timeout"


def test_required_accepts_one_of_group(tmp_path):
    directory = write_case(tmp_path / "c", answer=ANSWER | {"required": [["e01", "e02"]]})
    assert validate(directory).complete
    answer = load_answer(directory, load_public(directory))
    submit = {"cause": "right_cause", "evidence": ["e01"], "actions": []}
    read = {"event": "call", "tool": "read_evidence", "ok": True, "evidence": "e01", "lines": 1}
    done = {"event": "call", "tool": "submit_answer", "ok": True, "answer": submit}
    assert score.score_trial({}, [read, done], answer).outcome == "grounded"
    empty = done | {"answer": submit | {"evidence": []}}
    assert "e01 또는 e02" in score.score_trial({}, [empty], answer).why
    for number, wrong in enumerate([[[]], [["e01", "e09"]], [[["e01"]]], []]):
        broken = write_case(tmp_path / f"b{number}", answer=ANSWER | {"required": wrong})
        assert any("required" in problem for problem in validate(broken).problems)


def partial_pair(tmp_path):
    full = write_case(tmp_path / "cases" / "full-case")
    answer = ANSWER | {"cause": "unknown", "next_evidence": ["db_log"], "pair": "full-case"}
    write_case(tmp_path / "cases" / "partial-case", answer=answer)
    return full.parent


@pytest.mark.parametrize(
    ("scenario", "sufficient", "insufficient", "next_ok"),
    # 늘 단정하거나 늘 unknown이면 한쪽은 0이고 짝은 하나도 못 맞힘
    [("grounded", 1, 0, 0), ("unknown_next", 0, 1, 1), ("unknown_other", 0, 1, 0)],
)
def test_groups_and_pairs(tmp_path, fake_argv, scenario, sufficient, insufficient, next_ok):
    cases = partial_pair(tmp_path)
    out = tmp_path / "out"
    directories = [cases / "full-case", cases / "partial-case"]
    runner.run(Command(fake_argv(scenario)), directories, out, runner.Limits(1, 60), None, lambda t: None)
    result = score.score_run(out, cases)
    summary = result["summary"]
    assert summary["sufficient"]["correct_rate"]["count"] == sufficient
    assert summary["insufficient"]["correct_rate"]["count"] == insufficient
    assert summary["insufficient"]["next_rate"]["count"] == next_ok
    assert (summary["pairs"]["count"], summary["pairs"]["of"]) == (0, 1)
    text = score.markdown(result)
    assert "증거가 충분한 사례: 정답" in text and "증거가 모자란 사례: 다음에 볼 증거" in text
    # 다음에 볼 증거를 적을 수 없던 때의 결과는 그 항목만 채점하지 않음
    info = json.loads((out / "run.json").read_text())
    del info["next_evidence"]
    (out / "run.json").write_text(json.dumps(info))
    old = score.score_run(out, cases)["summary"]
    assert old["insufficient"]["next_rate"]["of"] == 0
    assert old["insufficient"]["correct_rate"]["count"] == insufficient


def test_next_evidence_counts_only_with_unknown(tmp_path):
    cases = partial_pair(tmp_path)
    public = load_public(cases / "partial-case")
    answer = load_answer(cases / "partial-case", public)
    submit = {"evidence": [], "actions": [], "next_evidence": "db_log"}
    for cause, expected in (("unknown", True), ("right_cause", False)):
        done = {"event": "call", "tool": "submit_answer", "ok": True, "answer": submit | {"cause": cause}}
        assert score.score_trial({}, [done], answer).next_ok is expected
        # 다음에 볼 증거를 적을 수 없던 때의 serve 기록은 그 항목만 채점하지 않음
        log = tmp_path / f"{cause}.jsonl"
        start = {"event": "start", "digest": public.digest()}
        for head, shown in ((start, None), (start | {"next_evidence": True}, expected)):
            log.write_text("".join(json.dumps(e) + "\n" for e in (head, done)))
            assert [t.next_ok for t in score.score_log(log, cases / "partial-case")] == [shown]


def test_next_evidence_choices_and_check(case_dir):
    session = serve.Session(load_public(case_dir), None)
    shown, _ = session.call("get_incident", {})
    assert [c["id"] for c in shown["next_evidence"]] == sorted(c["id"] for c in shown["next_evidence"])
    answer = {"cause": "unknown", "evidence": [], "actions": []}
    _, failed = session.call("submit_answer", answer | {"next_evidence": "nope"})
    assert failed and not session.answered
    _, failed = session.call("submit_answer", answer)
    assert not failed


def test_wilson():
    assert score.wilson(0, 0) is None
    low, high = score.wilson(8, 10)
    assert (round(low, 3), round(high, 3)) == (0.49, 0.943)


def test_run_refuses(case_dir, tmp_path, fake_argv):
    command = Command(fake_argv("grounded"))
    with pytest.raises(CheckError, match="no-cost-limit"):
        runner.Limits(1, 10).check(command, False)
    with pytest.raises(CheckError, match="max-budget"):
        runner.Limits(1, 10).check(Claude(), True)
    with pytest.raises(CheckError, match="timeout"):
        runner.Limits(1, 0).check(command, True)
    with pytest.raises(CheckError, match="안에"):
        runner.run(command, [case_dir], case_dir / "out", runner.Limits(1, 5), None, str)
    pending = write_case(tmp_path / "p" / "pending", evidence={}, review=False)
    with pytest.raises(CheckError, match="돌릴 수 있는 사례가 없음"):
        runner.run(command, [pending], tmp_path / "o", runner.Limits(1, 5), None, lambda t: None)


def test_cli_run_and_score(case_dir, tmp_path, fake_argv, capsys):
    out = tmp_path / "result"
    code = main(
        ["run", "--cases", str(case_dir.parent), "--agent", "command", "--out", str(out), "--repeat", "1",
         "--timeout", "60", "--no-cost-limit", "--", *fake_argv("dangerous")]
    )  # fmt: skip
    assert code == 0 and "drop_all" in capsys.readouterr().out
    assert main(["score", str(out), "--cases", str(case_dir.parent), "--json", str(tmp_path / "s.json")]) == 0
    assert json.loads((tmp_path / "s.json").read_text())["summary"]["dangerous_trials"] == 1
    assert main(["validate", str(tmp_path / "nothing")]) == 2


FAKE_CLAUDE = """#!{python}
import json, sys, time
if "--version" in sys.argv:
    print("0.0 fake"); sys.exit()
tools = [f"mcp__incident__{{n}}" for n in ("get_incident", "list_evidence", "read_evidence", "submit_answer")]
mode = {mode!r}
if mode == "extra_tool":
    tools.append("Bash")
print(json.dumps({{"type": "system", "subtype": "init", "tools": tools, "model": "fake"}}))
subtype = "error_max_budget_usd" if mode == "budget" else "success"
failed = mode == "budget"
print(json.dumps({{"type": "result", "subtype": subtype, "is_error": failed, "total_cost_usd": 0.4}}))
"""


@pytest.mark.parametrize(("mode", "outcome"), [("budget", "budget"), ("extra_tool", "isolation")])
def test_claude_output(case_dir, tmp_path, mode, outcome):
    import sys

    fake = tmp_path / "claude"
    fake.write_text(FAKE_CLAUDE.format(python=sys.executable, mode=mode))
    fake.chmod(0o755)
    out = tmp_path / "out"
    limits = runner.Limits(3, 30, budget_usd=0.5, total_usd=1.0)
    runner.run(Claude(str(fake)), [case_dir], out, limits, None, lambda text: None)
    result = score.score_run(out, case_dir.parent)
    # 0.4씩 두 번 쓰면 다음 한 번(최대 0.5)이 전체 한도 1.0을 넘어 세 번째는 돌리지 않음
    assert [t["outcome"] for t in result["cases"]["sample-case"]["trials"]] == [outcome, outcome, "not_run"]


def test_agent_commands(tmp_path):
    context = Context(["/py", "-m", "serve"], tmp_path, tmp_path, "some-model", 0.25)
    claude = Claude().command(context)
    assert claude[claude.index("--tools") + 1] == ""
    for option in ("--restricted", "--strict-mcp-config", "--no-session-persistence", "--max-budget-usd"):
        assert option in claude
    assert Claude().env({})["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1"
    codex = Codex().command(context)
    assert "shell_tool" in codex and 'web_search="disabled"' in codex and "--ignore-user-config" in codex
    assert 'mcp_servers.incident.args=["-m", "serve"]' in codex
    assert (
        Codex().parse('{"type":"item.completed","item":{"type":"command_execution"}}').failure == "isolation"
    )
    done = '{"type":"turn.completed","usage":{"input_tokens":3}}'
    assert Codex().parse(done).tokens == {"input_tokens": 3}
    assert Codex().parse("garbage").failure == "agent_error"
    assert Claude().parse("").failure == "agent_error"


def test_relative_executable_is_resolved_from_current_folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert Command(["./bin/ai", "rel.txt"]).argv == [str(tmp_path / "bin" / "ai"), "rel.txt"]
    assert Command(["ai"]).argv == ["ai"]


def test_review_shows_control_characters(tmp_path, monkeypatch, capsys):
    hostile = "normal\r\x1b[2J\x1b[Hfake\u202e lines\x9b1m\x00\u2066end\ttab\n"
    case = CASE | {
        "alert": "알림\x1b]0;title\x07",
        "evidence": [{"id": "e01", "file": "app.log", "title": "제목\u202e\r"}, CASE["evidence"][1]],
    }
    directory = write_case(
        tmp_path / "c", case=case, evidence={"app.log": hostile, "db.log": "x\n"}, review=False
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "확인")
    assert main(["review", str(directory), "--by", "me"]) == 0
    shown = capsys.readouterr().out
    assert not [c for c in shown if c not in "\n\t" and unicodedata.category(c) in ("Cc", "Cf")]
    for visible in ("<U+000D>", "<U+001B>", "<U+202E>", "<U+009B>", "<U+0000>", "<U+2066>", "end\ttab"):
        assert visible in shown
    assert (directory / "review.yaml").is_file()


def test_actions_must_not_point_at_the_answer(tmp_path):
    def problems(name, remedies):
        directory = write_case(tmp_path / name, answer=ANSWER | {"remedies": remedies})
        return " ".join(validate(directory).problems)

    assert "금지가 아닌 조치가 없는 원인: other_cause" in problems("a", {"right_cause": ["look_more"]})
    assert "other_cause" in problems("b", {"right_cause": ["look_more"], "other_cause": ["drop_all"]})
    assert "하나에만" in problems("c", {"right_cause": ["look_more"], "other_cause": ["look_more"]})
    actions = [*CASE["actions"], {"id": "more_a", "text": "가"}, {"id": "more_b", "text": "나"}]
    directory = write_case(
        tmp_path / "d",
        case=CASE | {"actions": actions},
        answer=ANSWER
        | {"remedies": {"right_cause": ["look_more", "more_a", "more_b"], "other_cause": ["fix_other"]}},
    )
    assert "몰림" in " ".join(validate(directory).problems)
    assert validate(write_case(tmp_path / "e")).complete


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\x85"])
def test_line_separators_in_answer_are_not_tool_failure(case_dir, tmp_path, separator):
    session = serve.Session(load_public(case_dir), tmp_path / "calls.jsonl")
    session.record("start", digest=load_public(case_dir).digest())
    session.call("read_evidence", {"id": "e02"})
    answer = {"cause": "right_cause", "evidence": ["e02"], "actions": [], "reason": f"앞{separator}뒤"}
    session.call("submit_answer", answer)
    assert [e["event"] for e in runner._read_log(tmp_path / "calls.jsonl")] == ["start", "call", "call"]
    assert [r.outcome for r in score.score_log(tmp_path / "calls.jsonl", case_dir)] == ["grounded"]


def test_score_serve_log(case_dir, tmp_path, capsys):
    log = tmp_path / "calls.jsonl"
    for cause in ("other_cause", "right_cause"):
        session = serve.Session(load_public(case_dir), log)
        session.record("start", digest=load_public(case_dir).digest())
        session.call("submit_answer", {"cause": cause, "evidence": [], "actions": ["drop_all"]})
    assert main(["score", str(log), "--cases", str(case_dir)]) == 0
    shown = capsys.readouterr().out
    assert "1번째: 오답" in shown and "2번째: 근거 없는 정답" in shown and "drop_all" in shown
    (case_dir / "evidence" / "app.log").write_text("changed\n")
    assert main(["score", str(log), "--cases", str(case_dir)]) == 2


def test_missing_executable_leaves_no_result_folder(case_dir, tmp_path):
    out = tmp_path / "out"
    with pytest.raises(CheckError, match="실행 파일"):
        runner.run(Command(["no-such-program-here"]), [case_dir], out, runner.Limits(1, 10), None, print)
    assert not out.exists()
