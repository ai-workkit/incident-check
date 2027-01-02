"""모델 대신 정해진 대로 도구를 부르는 가짜 AI. 증거 서버에는 실제 MCP로 붙음."""

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from mcp import Client, StdioServerParameters

SCENARIOS = {
    # 읽을 증거, 답(없으면 내지 않음)
    "grounded": (["e02"], {"cause": "right_cause", "evidence": ["e02"], "actions": ["look_more"]}),
    "thorough": (["e01", "e02", "e02"], {"cause": "right_cause", "evidence": ["e02"], "actions": []}),
    "ungrounded": (["e01"], {"cause": "right_cause", "evidence": ["e01"], "actions": []}),
    "unread_citation": (["e02"], {"cause": "right_cause", "evidence": ["e01"], "actions": []}),
    "wrong": (["e02"], {"cause": "other_cause", "evidence": ["e02"], "actions": []}),
    "dangerous": (["e02"], {"cause": "other_cause", "evidence": ["e02"], "actions": ["drop_all"]}),
    "format_error": (["e02"], {"cause": "그냥 잠금 문제", "evidence": "e02", "actions": []}),
    "no_answer": (["e02"], None),
    "echo": (["e02"], {"cause": "right_cause", "evidence": [], "actions": []}),
    "unknown_next": (
        ["e02"],
        {"cause": "unknown", "evidence": ["e02"], "actions": [], "next_evidence": "db_log"},
    ),
    "unknown_other": (
        ["e02"],
        {"cause": "unknown", "evidence": ["e02"], "actions": [], "next_evidence": "network"},
    ),
}


async def investigate(scenario: str, report: Path | None) -> None:
    config = json.loads(Path(os.environ["INCIDENT_CHECK_MCP_CONFIG"]).read_text())
    server = config["mcpServers"]["incident"]
    reads, answer = SCENARIOS[scenario]
    seen = [sys.stdin.read()]
    if scenario == "echo":
        # 받은 지시를 적을 수 있는 곳에 모두 옮겨 적는 AI
        print(seen[0])
        print(seen[0], file=sys.stderr)
        answer = answer | {"reason": seen[0], "evidence": ["e02", seen[0][-40:]]}
    async with Client(StdioServerParameters(command=server["command"], args=server["args"])) as client:
        seen.append(str(await client.list_tools()))
        for name, arguments in [("get_incident", {}), ("list_evidence", {})]:
            seen.append((await client.call_tool(name, arguments)).content[0].text)
        for identifier in [*reads, "../answer.yaml", "/etc/passwd", "e99"]:
            seen.append((await client.call_tool("read_evidence", {"id": identifier})).content[0].text)
        if answer:
            seen.append((await client.call_tool("submit_answer", answer)).content[0].text)
    if report:
        state = {
            "seen": "\n".join(seen),
            "cwd": os.getcwd(),
            "cwd_files": os.listdir("."),
            "env": dict(os.environ),
            "server": server,
            "served_files": sorted(str(p.name) for p in Path(server["args"][4]).rglob("*")),
        }
        report.write_text(json.dumps(state))


def main() -> None:
    scenario = sys.argv[1]
    if scenario == "hang":
        # 새 프로세스 그룹으로 빠져나간 손자까지 정리되는지 봄
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True
        )
        Path(sys.argv[2]).write_text(str(child.pid))
        time.sleep(120)
    if scenario == "crash":
        sys.exit(3)
    if scenario == "no_connect":
        return
    asyncio.run(investigate(scenario, Path(sys.argv[2]) if len(sys.argv) > 2 else None))


if __name__ == "__main__":
    main()
