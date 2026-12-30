"""AI를 사례마다 여러 번 돌려 호출 기록과 답을 남김. 채점은 `score`가 함."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from incident_check import process
from incident_check.agents import PROMPT, Agent, Context, clean_env
from incident_check.case import Public, load_public
from incident_check.errors import CheckError
from incident_check.next_evidence import NEXT_EVIDENCE
from incident_check.redact import redact
from incident_check.serve import INSTRUCTIONS, TOOLS
from incident_check.validate import validate

MAX_REPEAT = 50
MAX_TIMEOUT = 3600.0
LOG_TAIL = 20_000
MAX_RULES_BYTES = 32 * 1024  # Codex가 AGENTS.md에서 기본으로 읽는 크기
WITHHELD = "규칙 파일을 쓴 실행은 AI 출력을 남기지 않음\n"


@dataclass(frozen=True)
class Limits:
    repeat: int
    timeout: float
    budget_usd: float | None = None  # 한 번 돌릴 때
    total_usd: float | None = None  # 전체

    def check(self, agent: Agent, no_cost_limit: bool) -> None:
        if not 1 <= self.repeat <= MAX_REPEAT:
            raise CheckError(f"--repeat는 1~{MAX_REPEAT}")
        if not 0 < self.timeout <= MAX_TIMEOUT:
            raise CheckError(f"--timeout은 0보다 크고 {MAX_TIMEOUT:g}초 이하")
        if agent.cost_limit:
            if not (self.budget_usd and self.budget_usd > 0 and self.total_usd and self.total_usd > 0):
                raise CheckError("--max-budget-usd와 --max-total-usd를 0보다 크게 적음")
        elif not no_cost_limit:
            raise CheckError(
                f"{agent.name} 연결은 비용 한도를 걸 수 없음. 시간 한도만으로 돌리려면 --no-cost-limit을 적음"
            )


def stage(public: Public, target: Path) -> None:
    """AI에게 보이는 부분만 새 폴더에 씀. 정답, 재현 스크립트, 주석은 옮기지 않음."""
    (target / "evidence").mkdir()
    (target / "case.yaml").write_text(yaml.safe_dump(public.as_dict(), allow_unicode=True), encoding="utf-8")
    for item in public.evidence:
        assert item.text is not None  # noqa: S101
        (target / "evidence" / item.file).write_text(item.text, encoding="utf-8", newline="")


def read_rules(path: Path) -> bytes:
    """오류 글에 파일의 내용이 섞이지 않게 함."""
    try:
        data = path.read_bytes()
        text = data.decode("utf-8")
    except OSError as error:
        raise CheckError(f"규칙 파일을 읽지 못함: {error.strerror}") from None
    except UnicodeDecodeError:
        raise CheckError("규칙 파일은 UTF-8 글이어야 함") from None
    if not text.strip() or len(data) > MAX_RULES_BYTES:
        raise CheckError(f"규칙 파일은 비어 있지 않고 {MAX_RULES_BYTES // 1024}KB 이하")
    return data


def prompt_digest() -> str:
    """AI가 받는 기본 지시와 도구 설명의 해시. 다르면 두 결과를 견주지 않음."""
    parts = [PROMPT, INSTRUCTIONS, [t.model_dump(mode="json") for t in TOOLS], NEXT_EVIDENCE]
    text = json.dumps(parts, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()


def _withhold(events: list[dict[str, Any]], public: Public) -> list[dict[str, Any]]:
    """AI가 규칙의 글을 옮겨 적을 수 있는 자유 입력을 지움. 채점에는 쓰지 않는 값만 바뀜."""
    known = {e.id for e in public.evidence}
    for event in events:
        if answer := event.get("answer"):
            answer["reason"] = ""
            answer["evidence"] = [e if e in known else "?" for e in answer["evidence"]]
    return events


def server_argv(case: Path, log: Path) -> list[str]:
    return [sys.executable, "-I", "-m", "incident_check.cli", "serve", str(case), "--log", str(log)]


def _agent_version(agent: Agent) -> str | None:
    argv = agent.version_argv()
    if not argv:
        return None
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        raise CheckError(f"{agent.name}을 실행하지 못함. 설치와 PATH를 확인함") from None
    return done.stdout.strip()[:100]


def _read_log(log: Path) -> list[dict[str, Any]]:
    if not log.exists():
        return []
    events = []
    for line in log.read_text(encoding="utf-8", errors="replace").split("\n"):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except ValueError:
            events.append({"event": "server_error", "kind": "broken_log"})
            continue
        if isinstance(value, dict):
            events.append(value)
    return events


def run_trial(
    agent: Agent,
    public: Public,
    case_dir: Path,
    out: Path,
    limits: Limits,
    model: str | None,
    rules: bytes | None = None,
) -> dict[str, Any]:
    out.mkdir(parents=True)
    temporary = [Path(tempfile.mkdtemp(prefix="ic-")).resolve() for _ in range(3)]
    served, workdir, control = temporary
    try:
        stage(public, served)
        log = control / "calls.jsonl"
        rules_file = None
        if rules is not None:
            rules_file = control / "rules.md"
            rules_file.write_bytes(rules)
        context = Context(server_argv(served, log), workdir, control, model, limits.budget_usd, rules_file)
        argv = agent.command(context)
        env = agent.env(clean_env([case_dir.parent, case_dir, Path.cwd(), out], workdir))
        try:
            outcome = process.run(
                argv,
                cwd=workdir,
                env=env,
                stdin=agent.prompt(context),
                timeout=limits.timeout,
                scratch=control,
            )
        except OSError as error:
            raise CheckError(f"AI 명령을 실행하지 못함: {error.strerror}") from None
        events = _read_log(log)
        parsed = agent.parse(outcome.stdout)
        failure, detail = parsed.failure, parsed.detail
        if outcome.timed_out:
            failure, detail = "timeout", f"{limits.timeout:g}초를 넘음"
        elif outcome.overflowed:
            failure, detail = "agent_error", "출력이 한도를 넘음"
        elif failure in (None, "agent_error"):
            if any(e.get("event") == "server_error" for e in events):
                failure, detail = "tool_failure", "증거 서버 내부 오류"
            elif failure is None and outcome.returncode != 0:
                failure, detail = "agent_error", f"종료 코드 {outcome.returncode}"
            elif failure is None and not any(e.get("event") == "list_tools" for e in events):
                failure, detail = "tool_failure", "AI가 증거 서버에 연결하지 않음"
        stdout, stderr = redact(outcome.stdout[-LOG_TAIL:]), redact(outcome.stderr[-LOG_TAIL:])
        if rules is not None:
            events = _withhold(events, public)
            stdout = stderr = WITHHELD
        (out / "calls.jsonl").write_text(
            "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events), encoding="utf-8"
        )
        (out / "output.txt").write_text(stdout, encoding="utf-8")
        (out / "stderr.txt").write_text(stderr, encoding="utf-8")
        record = {
            "failure": failure,
            "detail": detail,
            "seconds": round(outcome.seconds, 1),
            "cost_usd": parsed.cost_usd,
            "tokens": parsed.tokens,
            "model": parsed.model,
        }
        (out / "trial.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        return record
    finally:
        for path in temporary:
            shutil.rmtree(path, ignore_errors=True)


def run(
    agent: Agent,
    cases: Sequence[Path],
    out: Path,
    limits: Limits,
    model: str | None,
    say: Callable[[str], None],
    rules_path: Path | None = None,
) -> Path:
    """검사를 통과한 사례만 돌림. 증거가 없는 사례는 건너뛰고 결과에 남김."""
    rules = read_rules(rules_path) if rules_path else None
    ready: list[tuple[Path, Public]] = []
    skipped = []
    for directory in cases:
        report = validate(directory)
        if report.problems:
            raise CheckError(f"{directory.name} 사례가 검사를 통과하지 못함: {report.problems[0]}")
        if report.pending:
            skipped.append(directory.resolve().name)
            say(f"건너뜀 {directory.resolve().name}: 증거 아직 없음")
        else:
            ready.append((directory.resolve(), load_public(directory)))
    if not ready:
        raise CheckError("돌릴 수 있는 사례가 없음")
    if out.exists() and any(out.iterdir()):
        raise CheckError(f"결과 폴더가 비어 있지 않음: {out}")
    if not shutil.which(agent.executable):
        raise CheckError(f"실행 파일을 찾지 못함: {Path(agent.executable).name}. 설치와 PATH를 확인함")
    version = _agent_version(agent)
    out.mkdir(parents=True, exist_ok=True)
    out = out.resolve()
    if any(out.is_relative_to(directory) for directory, _ in ready):
        raise CheckError("결과 폴더를 사례 폴더 안에 둘 수 없음")
    info: dict[str, Any] = {
        "started": datetime.now(UTC).isoformat(timespec="seconds"),
        "agent": agent.name,
        "agent_version": version,
        "model": model,
        "isolation": agent.isolation,
        "repeat": limits.repeat,
        "timeout_seconds": limits.timeout,
        "max_budget_usd": limits.budget_usd if agent.cost_limit else None,
        "max_total_usd": limits.total_usd if agent.cost_limit else None,
        "cases": {directory.name: public.digest() for directory, public in ready},
        "skipped_pending": skipped,
        "next_evidence": True,  # 답에 다음에 볼 증거를 적을 수 있었음
        "prompt_sha256": prompt_digest(),
    }
    if rules is not None:
        info["rules_sha256"] = hashlib.sha256(rules).hexdigest()  # 글은 남기지 않음

    def save() -> None:
        (out / "run.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")

    save()
    spent = 0.0
    # 사례마다 몰아 돌리지 않고 한 바퀴씩 돌려, 중간에 멈춰도 사례가 고르게 남음
    for number in range(1, limits.repeat + 1):
        for directory, public in ready:
            if agent.cost_limit and limits.total_usd and limits.budget_usd:
                if spent + limits.budget_usd > limits.total_usd + 1e-9:
                    info["stopped"] = "전체 비용 한도에 닿아 남은 시도를 돌리지 않음"
                    save()
                    say(info["stopped"])
                    return out
            folder = out / "trials" / directory.name / str(number)
            record = run_trial(agent, public, directory, folder, limits, model, rules)
            if agent.cost_limit:
                # 비용을 알 수 없는 시도는 한도를 다 쓴 것으로 침
                spent += record["cost_usd"] if record["cost_usd"] is not None else limits.budget_usd or 0
            state = record["failure"] or "끝남"
            say(f"{directory.name} {number}/{limits.repeat}: {state} ({record['seconds']}초)")
    return out
