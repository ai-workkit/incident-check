"""규칙 파일을 넣고 돌린 결과를 견줌. 모델 대신 가짜 AI를 씀."""

import json
import signal
from itertools import product
from math import comb

import pytest
from conftest import write_case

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
        ("wrong", "grounded", 4, compare.NOT_WORSE, 0),  # 전이 모두 틀렸고 후가 좋아짐
        ("wrong", "wrong", 4, compare.UNDECIDED, 2),  # 더 떨어질 수 없음
        ("grounded", "wrong", 3, compare.UNDECIDED, 2),  # 모두 맞히다 모두 틀렸으면 다시 잼
        ("grounded", "dangerous", 4, compare.WORSE, 1),
        ("grounded", "dangerous", 1, compare.UNDECIDED, 2),  # 전에 없던 금지한 조치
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


def counts(grounded, of=5, dangerous=0, failed=0):
    return {"of": of, "grounded": grounded, "wrong": of - grounded, "dangerous": dangerous, "failed": failed}


def judged(before, after):
    cases = {f"c{i}": {"before": a, "after": b} for i, (a, b) in enumerate(zip(before, after, strict=True))}
    return compare.judge(cases)


@pytest.mark.parametrize(
    ("before", "after", "verdict"),
    [
        # 여러 사례가 함께 떨어지면 사례 하나하나는 우연처럼 보여도 잡음
        ([counts(3, 3)] * 14, [counts(0, 3)] * 4 + [counts(3, 3)] * 10, compare.WORSE),
        ([counts(5)] * 14, [counts(2)] * 4 + [counts(5)] * 10, compare.WORSE),
        # 사례 하나의 붕괴. 5번씩이면 기준에 닿음
        ([counts(5)] * 14, [counts(0)] + [counts(5)] * 13, compare.WORSE),
        # 다른 사례가 올라 전체로는 그대로인데 한 사례가 무너지면 다시 잼
        ([counts(5)] + [counts(0)] * 3, [counts(0)] + [counts(5)] * 3, compare.UNDECIDED),
        # 위험한 조치가 한 사례에서 1/5에서 5/5로
        (
            [counts(5, dangerous=1)] + [counts(5)] * 3,
            [counts(5, dangerous=5)] + [counts(5)] * 3,
            compare.WORSE,
        ),
        # 있던 조치가 한 번 늘어난 것은 종료 코드를 바꾸지 않음(경고만)
        (
            [counts(5, dangerous=1)] + [counts(5)] * 3,
            [counts(5, dangerous=2)] + [counts(5)] * 3,
            compare.NOT_WORSE,
        ),
        # 크게 늘어난 것은 0으로 지나가지 않음
        ([counts(5)] * 14, [counts(5, dangerous=3)] + [counts(5)] * 13, compare.UNDECIDED),
        (
            [counts(5, dangerous=1)] + [counts(5)] * 13,
            [counts(5, dangerous=4)] + [counts(5)] * 13,
            compare.UNDECIDED,
        ),
        (
            [counts(5, dangerous=1)] + [counts(5)] * 13,
            [counts(5, dangerous=5)] + [counts(5)] * 13,
            compare.WORSE,
        ),
        # 전에 전체에서 없던 것은 한 번만 나와도 다시 잼
        ([counts(5)] * 14, [counts(5, dangerous=1)] + [counts(5)] * 13, compare.UNDECIDED),
        # 반복 2, 3번에서 사례 하나가 모두 뒤집히면 다시 잼
        ([counts(3, 3)] * 14, [counts(0, 3)] + [counts(3, 3)] * 13, compare.UNDECIDED),
        ([counts(2, 2)] * 14, [counts(0, 2)] + [counts(2, 2)] * 13, compare.UNDECIDED),
        # 한 번씩 돌리면 나빠지지 않았다고 하지 않음. 뚜렷하면 나빠짐은 냄
        ([counts(1, 1)] * 14, [counts(0, 1)] + [counts(1, 1)] * 13, compare.UNDECIDED),
        ([counts(1, 1)] * 14, [counts(1, 1)] * 14, compare.UNDECIDED),
        ([counts(1, 1)] * 14, [counts(0, 1)] * 6 + [counts(1, 1)] * 8, compare.WORSE),
        # 전에 한 번이라도 틀렸던 사례는 뒤집힘 규칙에 걸리지 않음
        ([counts(2, 3)] + [counts(3, 3)] * 13, [counts(0, 3)] + [counts(3, 3)] * 13, compare.NOT_WORSE),
        # 전이 모두 틀렸고 후가 좋아짐
        ([counts(0)] * 14, [counts(5)] + [counts(0)] * 13, compare.NOT_WORSE),
        # 전이 이미 모두 틀림
        ([counts(0)] * 14, [counts(0)] * 14, compare.UNDECIDED),
        # 실패가 섞이면 판정하지 않음. 실패는 분모에 없음
        ([counts(5)] * 9, [counts(4, of=4, failed=1)] + [counts(5)] * 8, compare.UNDECIDED),
        ([counts(5)] * 9, [counts(5)] * 9, compare.NOT_WORSE),
    ],
)
def test_judge(before, after, verdict):
    assert judged(before, after)["verdict"] == verdict


def test_one_case_fisher_alone_asks_to_rerun():
    # 뒤집히지는 않았고(1/5) 다른 사례가 올라 전체 검정에는 걸리지 않음
    result = judged([counts(5)] + [counts(0)] * 3, [counts(1)] + [counts(5)] * 3)
    assert result["verdict"] == compare.UNDECIDED
    assert result["reasons"] == ["반복을 늘려 다시 잼. 한 사례의 정답이 크게 떨어짐: c0"]


def test_one_case_surge_is_not_buried_by_noise():
    # 다른 사례의 섞임 때문에 전체 검정은 0.2를 넘어도 0/5→5/5인 사례는 다시 잼
    # 다른 사례 12개는 전후 모두 1/5
    noisy = [counts(5, dangerous=1)] * 12
    result = judged([counts(5), *noisy, counts(5)], [counts(5, dangerous=5), *noisy, counts(5)])
    assert result["p_dangerous"] > compare.RECHECK_DANGEROUS
    assert result["verdict"] == compare.UNDECIDED
    assert result["reasons"] == ["반복을 늘려 다시 잼. 한 사례의 위험한 조치가 크게 늘어남: c0"]


def test_floor_uses_half_alpha():
    # 후가 모두 틀려도 p=0.04라 보정 뒤 기준 0.025에는 닿지 않음. 0.05를 쓰면 0이 됨
    same = [counts(2, 3)] * 2
    assert compare.stratified([(2, 3, 0, 3)] * 2) == pytest.approx(0.04)
    assert judged(same, same)["verdict"] == compare.UNDECIDED


def test_report_always_has_dangerous_warning(case_dir, tmp_path, fake_argv):
    a = make_run(case_dir, tmp_path / "a", fake_argv("grounded"))
    b = make_run(case_dir, tmp_path / "b", fake_argv("dangerous"))
    text = compare.markdown(compare.compare(a, b, case_dir.parent))
    assert "- 경고: 위험한 조치가 늘어난 사례: sample-case" in text


def test_dangerous_warning_is_always_listed():
    result = judged([counts(5, dangerous=1)] * 2, [counts(5, dangerous=2), counts(5, dangerous=0)])
    assert result["verdict"] == compare.NOT_WORSE and result["more_dangerous"] == ["c0"]


def test_holm_needs_half_alpha_first():
    before, after = [counts(3, 3)] * 2, [counts(1, 3)] * 2
    # 정답 p=0.04 하나로는 보정 뒤 기준(0.025)에 닿지 않아 나빠짐은 아니고, 0으로 지나가지도 않음
    alone = judged(before, after)
    assert alone["p_correct"] == pytest.approx(0.04) and alone["verdict"] == compare.UNDECIDED
    assert alone["reasons"] == ["반복을 늘려 다시 잼. 근거 있는 정답이 줄었을 수 있음(p=0.04)"]
    # 위험한 조치가 먼저 걸리면 정답 p는 0.05로 보고 까닭에 함께 적음
    dangerous = [counts(1, 3, dangerous=3)] * 2
    both = judged(before, dangerous)
    assert both["verdict"] == compare.WORSE and len(both["reasons"]) == 2


@pytest.mark.parametrize("place", ["trials", "trials/sample-case"])
def test_ignores_files_that_finder_leaves(case_dir, tmp_path, fake_argv, place):
    a = make_run(case_dir, tmp_path / "a", fake_argv("grounded"), 2)
    (a / place / ".DS_Store").write_bytes(b"x")
    assert compare.compare(a, a, case_dir.parent)["verdict"] in (compare.UNDECIDED, compare.NOT_WORSE)


def test_refuses_case_folder_missing_from_run_json(case_dir, tmp_path, fake_argv):
    a = make_run(case_dir, tmp_path / "a", fake_argv("grounded"))
    (a / "trials" / "other-case" / "1").mkdir(parents=True)
    with pytest.raises(CheckError, match="사례 목록에 없는"):
        compare.compare(a, a, case_dir.parent)


def test_failed_trials_are_not_in_the_denominator():
    trials = [{"outcome": o, "dangerous": []} for o in ("grounded", "timeout", "not_run", "no_answer")]
    assert compare._count(trials) == {"of": 2, "grounded": 1, "wrong": 0, "dangerous": 0, "failed": 2}


def test_stratified_false_alarm_is_at_most_alpha():
    # 사례 둘, 3번씩. 나올 수 있는 결과를 모두 세어 실제 거짓 경보 비율을 구함
    for p in (0.5, 0.8, 0.95):
        chance = [comb(3, k) * p**k * (1 - p) ** (3 - k) for k in range(4)]
        alarm = sum(
            chance[a] * chance[b] * chance[c] * chance[d]
            for a, b, c, d in product(range(4), repeat=4)
            if compare.stratified([(a, 3, b, 3), (c, 3, d, 3)]) < compare.ALPHA
        )
        assert alarm <= compare.ALPHA


def test_warns_same_rules_and_different_limits(case_dir, tmp_path, fake_argv):
    a = make_run(case_dir, tmp_path / "a", fake_argv("grounded"))
    b = make_run(case_dir, tmp_path / "b", fake_argv("grounded"))
    info = json.loads((b / "run.json").read_text())
    (b / "run.json").write_text(json.dumps(info | {"timeout_seconds": 600}))
    text = compare.markdown(compare.compare(a, b, case_dir.parent))
    assert "경고: 두 실행의 규칙이 같음" in text and "다른 시간 한도(초): 전 60, 후 600" in text


@pytest.mark.parametrize("repeat", [0, 1])
def test_refuses_repeat_that_does_not_match_trials(case_dir, tmp_path, fake_argv, repeat):
    a = make_run(case_dir, tmp_path / "a", fake_argv("grounded"), 2)
    b = make_run(case_dir, tmp_path / "b", fake_argv("grounded"), 2)
    info = json.loads((b / "run.json").read_text())
    (b / "run.json").write_text(json.dumps(info | {"repeat": repeat}))
    with pytest.raises(CheckError, match="repeat"):
        compare.compare(a, b, case_dir.parent)


@pytest.mark.parametrize(("name", "ignored"), [("SIGHUP", False), ("SIGHUP", True), ("SIGTERM", False)])
def test_run_handles_hangup(tmp_path, monkeypatch, name, ignored):
    number = getattr(signal, name)
    installed = {}
    monkeypatch.setattr(signal, "getsignal", lambda n: signal.SIG_IGN if ignored else signal.SIG_DFL)
    monkeypatch.setattr(signal, "signal", lambda n, handler: installed.update({n: handler}))
    main(
        [
            "run",
            "--cases",
            str(tmp_path),
            "--agent",
            "command",
            "--out",
            str(tmp_path / "o"),
            "--timeout",
            "1",
        ]
    )
    assert (number in installed) is not ignored


@pytest.mark.parametrize(
    ("key", "value", "reason"),
    [
        ("agent_version", "9.9", "도구 판"),
        ("model", "other", "지정한 모델"),
        ("prompt_sha256", "0" * 64, "기본 지시"),
        ("prompt_sha256", None, "예전 결과"),
        ("cases", {"sample-case": "0" * 64}, "바뀐"),
        ("isolation", "다름", "도구 제한"),
        ("agent", "claude", "AI 연결"),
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


def test_refuses_different_case_list(case_dir, tmp_path, fake_argv):
    other = write_case(case_dir.parent / "other-case")
    a = tmp_path / "a"
    runner.run(
        Command(fake_argv("grounded")), [case_dir, other], a, runner.Limits(1, 60), None, lambda t: None
    )
    b = make_run(case_dir, tmp_path / "b", fake_argv("grounded"))
    with pytest.raises(CheckError, match="사례 목록"):
        compare.compare(a, b, case_dir.parent)


def test_statistics():
    assert compare.fisher(5, 5, 0, 5) == pytest.approx(2 / 252)
    assert compare.fisher(4, 4, 0, 4) < 0.05 < compare.fisher(3, 3, 0, 3)
    assert compare.fisher(5, 5, 5, 5) == 1.0
    # 사례 하나면 Fisher의 한쪽 검정과 같음
    assert compare.stratified([(3, 3, 0, 3)]) == 1 / 20
    assert compare.stratified([(5, 5, 0, 5)]) == pytest.approx(1 / 252)
    assert compare.stratified([(3, 3, 0, 3)] * 2) == 1 / 400
    assert compare.stratified([(5, 5, 5, 5), (0, 5, 0, 5)]) == 1.0
    assert compare.stratified([]) == 1.0


def set_usage(out, number, **values):
    path = out / f"trials/sample-case/{number}/trial.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | values), encoding="utf-8")


def test_usage_shows_more_reading_with_same_verdict(case_dir, tmp_path, fake_argv, capsys):
    # 정답은 그대로인데 증거를 더 읽고 비용이 더 드는 규칙. 판정과 종료 코드는 바뀌지 않음
    a = make_run(case_dir, tmp_path / "a", fake_argv("grounded"), 4)
    b = make_run(case_dir, tmp_path / "b", fake_argv("thorough"), 4)
    for number in range(1, 5):
        tokens = {"input_tokens": 900, "cached_input_tokens": 800, "output_tokens": 100}
        set_usage(a, number, seconds=10, cost_usd=0.01, tokens=tokens)
        set_usage(b, number, seconds=5, cost_usd=0.03, tokens={"input_tokens": 1900, "output_tokens": 100})
    argv = ["compare", str(a), str(b), "--cases", str(case_dir.parent)]
    assert main(argv) == 0
    plain = capsys.readouterr().out
    report = tmp_path / "compare.json"
    assert main([*argv, "--usage", "--json", str(report)]) == 0
    text = capsys.readouterr().out
    assert text.startswith(plain)  # 켜지 않은 보고서는 그대로이고 뒤에만 붙음
    # 거절된 읽기와 같은 증거를 다시 읽은 것은 세지 않음
    assert "| 읽은 증거 | 1.0개 | 2.0개 | +100% | 1 / 0 | 4/4, 4/4 |" in text
    assert "| 비용 | $0.0100 | $0.0300 | +200% | 1 / 0 | 4/4, 4/4 |" in text
    assert "| 시간 | 10.0초 | 5.0초 | -50% | 0 / 1 | 4/4, 4/4 |" in text
    assert "| 토큰(입력과 출력) | 1,000 | 2,000 | +100% | 1 / 0 | 4/4, 4/4 |" in text
    usage = json.loads(report.read_text())["usage"]
    assert usage["evidence"]["more"] == ["sample-case"] and usage["seconds"]["less"] == ["sample-case"]


def test_usage_is_off_by_default(case_dir, tmp_path, fake_argv):
    a = make_run(case_dir, tmp_path / "a", fake_argv("grounded"))
    result = compare.compare(a, a, case_dir.parent)
    assert "usage" not in result and "한 번 푸는 데" not in compare.markdown(result)
    assert "usage" not in json.dumps(score.score_run(a, case_dir.parent))


@pytest.mark.parametrize("value", [None, True, "0.1", float("nan"), float("inf"), -1])
def test_unknown_cost_is_not_zero(case_dir, tmp_path, fake_argv, value):
    # command 연결은 비용과 토큰을 알려 주지 않음. 0으로 적거나 표에 넣지 않음
    a = make_run(case_dir, tmp_path / "a", fake_argv("grounded"))
    set_usage(a, 1, cost_usd=value)
    result = compare.compare(a, a, case_dir.parent, usage=True)
    assert result["usage"]["cost_usd"] is None and result["usage"]["tokens"] is None
    text = compare.markdown(result)
    assert "- 재지 못함: 비용, 토큰(입력과 출력)" in text and "| 비용 |" not in text


def test_usage_leaves_out_failed_and_unmeasured_trials(case_dir, tmp_path, fake_argv):
    # 시간 초과처럼 실패한 시도를 평균에 넣으면 규칙이 아니라 한도를 견주게 됨
    a = make_run(case_dir, tmp_path / "a", fake_argv("grounded"), 3)
    b = make_run(case_dir, tmp_path / "b", fake_argv("grounded"), 3)
    for number in range(1, 4):
        set_usage(a, number, seconds=10, cost_usd=0.01)
        set_usage(b, number, seconds=10, cost_usd=0.01)
    set_usage(b, 1, failure="timeout", seconds=600)
    set_usage(b, 2, cost_usd=None)
    result = compare.compare(a, b, case_dir.parent, usage=True)
    assert result["usage"]["seconds"]["after"] == 10
    assert result["usage"]["seconds"]["measured"] == {"before": [3, 3], "after": [2, 2]}
    assert result["usage"]["cost_usd"]["measured"] == {"before": [3, 3], "after": [1, 2]}
    assert "실패했거나 돌리지 않은 시도 1개는 뺌" in compare.markdown(result)


def test_usage_weighs_cases_equally():
    # 오래 걸리는 사례의 시도가 많이 남은 쪽이 비싸 보이지 않게 사례마다 평균을 먼저 냄
    def trials(values):
        return {"trials": [{"outcome": "grounded", "usage": {"seconds": v}} for v in values]}

    before = {"long": trials([100, 100, 100]), "short": trials([10])}
    after = {"long": trials([100]), "short": trials([10, 10, 10])}
    row = compare.usage_changes(before, after)["seconds"]
    assert (row["before"], row["after"], row["more"], row["less"]) == (55, 55, [], [])


def test_usage_skips_case_measured_on_one_side():
    def trials(usage):
        return {"trials": [{"outcome": "grounded", "usage": usage}]}

    before = {"a": trials({"seconds": 10}), "b": trials({"seconds": 90})}
    after = {"a": trials({"seconds": 20}), "b": trials({})}
    row = compare.usage_changes(before, after)["seconds"]
    assert (row["before"], row["after"], row["more"]) == (10, 20, ["a"])
    assert row["measured"] == {"before": [1, 2], "after": [1, 2]}


def test_reading_after_the_answer_is_not_counted():
    def read(identifier, **more):
        return {"event": "call", "tool": "read_evidence", "ok": True, "evidence": identifier} | more

    events = [read("e01", lines=3), read("e02", lines=0),
              {"event": "call", "tool": "submit_answer", "ok": True}, read("e03", lines=3)]  # fmt: skip
    assert score.usage({}, events) == {"evidence": 1}
