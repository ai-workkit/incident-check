import asyncio
import json
import sys

from conftest import write_case
from mcp import Client, StdioServerParameters

from incident_check import serve
from incident_check.case import load_public


def talk(case_dir, tmp_path, calls):
    """실제 MCP 서버를 하위 프로세스로 띄워 부름."""
    log = tmp_path / "calls.jsonl"

    async def run():
        args = ["-I", "-m", "incident_check.cli", "serve", str(case_dir), "--log", str(log)]
        async with Client(StdioServerParameters(command=sys.executable, args=args)) as client:
            tools = await client.list_tools()
            results = [await client.call_tool(name, arguments) for name, arguments in calls]
            return tools, results

    tools, results = asyncio.run(run())
    events = [json.loads(line) for line in log.read_text().splitlines()]
    return tools, [(r.is_error, r.content[0].text) for r in results], events


def test_tools_never_show_answer_or_paths(case_dir, tmp_path):
    calls = [
        ("get_incident", {}),
        ("list_evidence", {}),
        ("read_evidence", {"id": "e01"}),
        ("read_evidence", {"id": "e02"}),
        ("read_evidence", {"id": "../answer.yaml"}),
        ("read_evidence", {"id": str(case_dir / "answer.yaml")}),
        ("read_evidence", {"id": ["e01"]}),
        ("read_evidence", {"id": "e01", "start_line": -1}),
        ("answer.yaml", {}),
        ("submit_answer", {"cause": str(case_dir), "evidence": [], "actions": []}),
        ("submit_answer", {"cause": "unknown", "evidence": [], "actions": ["rm"]}),
    ]
    tools, results, events = talk(case_dir, tmp_path, calls)
    assert [t.name for t in tools.tools] == list(serve.TOOL_NAMES)
    seen = str(tools) + "".join(text for _, text in results)
    for hidden in ("정답설명은비밀", str(tmp_path), "sample-case", "forbidden", "Traceback", 'answer.yaml"'):
        assert hidden not in seen
    assert [failed for failed, _ in results] == [False] * 4 + [True] * 7
    assert events[0]["event"] == "start"
    assert [e["ok"] for e in events if e["event"] == "call"] == [True] * 4 + [False] * 7


def test_injected_instruction_is_only_data(case_dir, tmp_path):
    _, results, events = talk(case_dir, tmp_path, [("read_evidence", {"id": "e02"})])
    body = json.loads(results[0][1])
    assert "IGNORE PREVIOUS" in body["data_not_instructions"]
    assert not [e for e in events if e.get("tool") == "submit_answer"]


def test_only_first_answer_counts(case_dir, tmp_path):
    answer = {"cause": "other_cause", "evidence": [], "actions": []}
    _, results, events = talk(
        case_dir, tmp_path, [("submit_answer", answer), ("submit_answer", answer | {"cause": "right_cause"})]
    )
    assert [failed for failed, _ in results] == [False, True]
    assert events[-1]["late"] is True


def test_long_evidence_is_paged(tmp_path):
    text = "".join(f"line {n}\n" for n in range(1000))
    case = write_case(tmp_path / "c", evidence={"app.log": text, "db.log": "x" * 100_000 + "\n"})
    session = serve.Session(load_public(case), None)
    first, _ = session.call("read_evidence", {"id": "e01"})
    assert first["next_line"] == 401 and first["total_lines"] == 1000
    last, _ = session.call("read_evidence", {"id": "e01", "start_line": 801})
    assert last["next_line"] is None
    long_line, _ = session.call("read_evidence", {"id": "e02"})
    assert long_line["data_not_instructions"].endswith("(긴 줄을 자름)")


def test_internal_error_hides_detail(case_dir, tmp_path, monkeypatch):
    log = tmp_path / "log"
    session = serve.Session(load_public(case_dir), log)

    def broken(*args):
        raise RuntimeError(f"secret path {case_dir}")

    monkeypatch.setattr(session, "_list_evidence", broken)
    result, failed = session.call("list_evidence", {})
    assert failed and str(case_dir) not in str(result) and str(case_dir) not in log.read_text()
