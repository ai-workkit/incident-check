"""명령줄 입구."""

from __future__ import annotations

import argparse
import getpass
import json
import signal
import sys
import unicodedata
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

import yaml

from incident_check import agents, compare, runner, score
from incident_check.case import find_cases, load_public
from incident_check.errors import CheckError
from incident_check.redact import find_secrets
from incident_check.validate import validate


def _say(text: str) -> None:
    print(text, file=sys.stderr)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="incident-check", description="장애 사례로 AI의 원인 분석을 채점함")
    commands = parser.add_subparsers(dest="command", required=True)

    check = commands.add_parser("validate", help="사례를 검사함")
    check.add_argument("path", type=Path, help="사례 폴더나 사례들이 든 폴더")
    check.add_argument(
        "--allow-pending", action="store_true", help="증거가 아직 없는 사례를 실패로 치지 않음"
    )

    server = commands.add_parser("serve", help="사례의 증거를 MCP(표준 입출력)로 엶")
    server.add_argument("case", type=Path)
    server.add_argument("--log", type=Path, help="호출 기록(JSONL)")

    execute = commands.add_parser("run", help="AI를 여러 번 돌리고 채점함")
    execute.add_argument("--cases", type=Path, required=True)
    execute.add_argument("--agent", choices=("claude", "codex", "command"), required=True)
    execute.add_argument("--out", type=Path, required=True, help="결과를 쓸 빈 폴더")
    execute.add_argument("--repeat", type=int, default=5)
    execute.add_argument("--timeout", type=float, required=True, help="한 번에 쓸 수 있는 초")
    execute.add_argument("--max-budget-usd", type=float, help="한 번에 쓸 수 있는 비용(claude)")
    execute.add_argument("--max-total-usd", type=float, help="전체 비용(claude)")
    execute.add_argument("--no-cost-limit", action="store_true", help="비용 한도를 걸 수 없는 연결에 필수")
    execute.add_argument("--model")
    execute.add_argument("--rules", type=Path, help="AI의 지시에 더할 규칙 파일. 결과에는 해시만 남음")
    execute.add_argument("argv", nargs="*", help="command 연결의 명령. `--` 뒤에 적음")

    grade = commands.add_parser("score", help="남은 실행 결과를 다시 채점함")
    grade.add_argument("run_dir", type=Path, help="run 결과 폴더나 serve --log 파일")
    grade.add_argument("--cases", type=Path, required=True, help="파일을 채점하면 사례 폴더 하나")
    grade.add_argument("--json", type=Path)
    grade.add_argument("--markdown", type=Path)

    diff = commands.add_parser(
        "compare", help="규칙을 바꾸기 전후의 결과를 견줌. 종료 코드 0 유지, 1 나빠짐, 2 판정 못 함"
    )
    diff.add_argument("before", type=Path, help="바꾸기 전 run 결과 폴더")
    diff.add_argument("after", type=Path, help="바꾼 뒤 run 결과 폴더")
    diff.add_argument("--cases", type=Path, required=True)
    diff.add_argument(
        "--usage",
        action="store_true",
        help="한 번 푸는 데 든 비용, 시간, 토큰, 읽은 증거도 견줌. 판정은 그대로임",
    )
    diff.add_argument("--json", type=Path)
    diff.add_argument("--markdown", type=Path)

    collect = commands.add_parser("record", help="돌고 있는 시스템에서 사례 초안을 만듦")
    collect.add_argument("config", type=Path)
    collect.add_argument("--out", type=Path, required=True)
    collect.add_argument("--allow-privileged-role", action="store_true")

    review = commands.add_parser("review", help="가린 증거를 사람이 확인했다고 적음")
    review.add_argument("case", type=Path)
    review.add_argument("--by", default=None)
    return parser


def _validate(path: Path, allow_pending: bool) -> int:
    failed = 0
    for directory in find_cases(path):
        report = validate(directory)
        name = directory.resolve().name
        if report.problems:
            failed += 1
            print(f"실패 {name}")
            for problem in report.problems:
                print(f"  - {problem}")
        elif report.pending:
            failed += not allow_pending
            print(f"증거 없음 {name}: 형식만 확인함")
        else:
            print(f"통과 {name}")
    return 1 if failed else 0


def _visible(text: str) -> str:
    """제어 문자와 방향 제어 문자를 보이는 글자로 바꿈.

    증거가 터미널 화면을 지우거나 글자 순서를 바꿔 다르게 보이지 못하게 함.
    """
    return "".join(
        f"<U+{ord(c):04X}>" if c not in "\n\t" and unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") else c
        for c in text
    )


def _review(case: Path, by: str | None) -> int:
    if not sys.stdin.isatty():
        raise CheckError("review는 사람이 터미널에서 직접 실행함")
    public = load_public(case)
    if public.pending:
        raise CheckError("확인할 증거가 없음")
    for item in public.evidence:
        text = item.text or ""
        print(_visible(f"\n===== {item.id} {item.title} ({item.file}) =====\n{text}"))
        if found := find_secrets(text):
            raise CheckError(
                f"{item.file}에 비밀 값으로 보이는 것이 남음: {found[0][0]}, {found[0][1]}번째 줄"
            )
    print(_visible(f"\n알림: {public.alert}"))
    print("남은 개인 정보, 내부 이름, 비밀 값, 정답을 알려 주는 글이 없으면 「확인」을 입력")
    if input("> ").strip() != "확인":
        raise CheckError("확인하지 않음")
    mark = {"reviewed_by": by or getpass.getuser(), "digest": public.digest()}
    (case / "review.yaml").write_text(yaml.safe_dump(mark, allow_unicode=True, sort_keys=False), "utf-8")
    return 0


def _report(result: dict[str, object], json_path: Path | None, markdown_path: Path | None) -> int:
    text = score.markdown(result)
    print(text, end="")
    if json_path:
        json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    if markdown_path:
        markdown_path.write_text(text, encoding="utf-8")
    return score.exit_code(result)


def _score_log(log: Path, case: Path) -> int:
    results = score.score_log(log, case)
    for number, result in enumerate(results, 1):
        parts = [f"{number}번째: {score.LABELS[result.outcome]}"]
        if result.cause:
            parts.append(f"답 {result.cause}")
        if result.dangerous:
            parts.append(f"위험한 조치 {', '.join(result.dangerous)}")
        if result.why:
            parts.append(result.why)
        print(_visible(" / ".join(parts)))
    return 2 if any(r.outcome in score.FAILED for r in results) else 0


def _run(args: argparse.Namespace) -> int:
    agent: agents.Agent
    if args.agent == "command":
        agent = agents.Command(args.argv)
    elif args.argv:
        raise CheckError("`--` 뒤의 명령은 --agent command에서만 씀")
    else:
        agent = agents.Claude() if args.agent == "claude" else agents.Codex()
    limits = runner.Limits(args.repeat, args.timeout, args.max_budget_usd, args.max_total_usd)
    limits.check(agent, args.no_cost_limit)
    _say(f"도구 제한: {agent.isolation}")
    out = runner.run(agent, find_cases(args.cases), args.out, limits, args.model, _say, args.rules)
    result = score.score_run(out, args.cases)
    stamp = datetime.now().strftime("%H%M%S")
    return _report(result, out / f"score-{stamp}.json", out / f"score-{stamp}.md")


def _interrupt(number: int, frame: object) -> None:
    raise KeyboardInterrupt


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        # 종료 신호를 받아도 띄운 AI와 임시 폴더를 정리하고 끝냄
        if args.command == "run":
            signal.signal(signal.SIGTERM, _interrupt)
            # nohup처럼 끊김을 무시하게 해 둔 실행은 그대로 둠
            if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:
                signal.signal(signal.SIGHUP, _interrupt)
        if args.command == "validate":
            return _validate(args.path, args.allow_pending)
        if args.command == "serve":
            from incident_check.serve import serve

            serve(args.case, args.log)
            return 0
        if args.command == "run":
            return _run(args)
        if args.command == "score" and args.run_dir.is_file():
            return _score_log(args.run_dir, args.cases)
        if args.command == "score":
            result = score.score_run(args.run_dir, args.cases)
            return _report(result, args.json, args.markdown)
        if args.command == "compare":
            compared = compare.compare(args.before, args.after, args.cases, args.usage)
            text = compare.markdown(compared)
            print(text, end="")
            if args.json:
                args.json.write_text(json.dumps(compared, ensure_ascii=False, indent=2), encoding="utf-8")
            if args.markdown:
                args.markdown.write_text(text, encoding="utf-8")
            return compare.exit_code(compared)
        if args.command == "record":
            from incident_check.record import record

            record(args.config, args.out, allow_privileged=args.allow_privileged_role, say=_say)
            return 0
        return _review(args.case, args.by)
    except CheckError as error:
        _say(f"incident-check: {error}")
        return 2
    except OSError as error:
        _say(f"incident-check: 파일이나 프로세스를 다루지 못함: {error.strerror or type(error).__name__}")
        return 2
    except KeyboardInterrupt:
        _say("incident-check: 중단함")
        return 130


if __name__ == "__main__":
    sys.exit(main())
