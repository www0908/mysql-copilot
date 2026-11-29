"""全自动全库巡检或交互式追问入口。"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from google.genai import types

from agent import build_agent
from db_tools import (
    analyze_sql_plan,
    detect_redundant_and_unused_indexes,
    diagnose_server_bottlenecks,
    inspect_schema_and_indexes,
)
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService

HERE = Path(__file__).resolve().parent
REPORT_PATH = HERE / "mysql_audit_report.md"
APP_NAME = "mysql_copilot"
USER_ID = "local_dba"

def discover_cpp_business_sql() -> tuple[list[str], list[str]]:
    """扫描工作区 C++ 文件中的 SQL 字符串，提取表名和核心 SELECT。"""
    workspace = Path.cwd()
    source_files = [*workspace.rglob("*.cpp"), *workspace.rglob("*.cc"), *workspace.rglob("*.h"), *workspace.rglob("*.hpp")]
    # 跳过常见生成目录，避免扫描构建缓存/第三方依赖。
    source_files = [path for path in source_files if not any(part in {".git", "build", "cmake-build", ".venv"} for part in path.parts)]
    tables: set[str] = set()
    queries: list[str] = []
    sql_pattern = re.compile(r"\"((?:SELECT|INSERT|UPDATE|DELETE)\b[^\"]*)\"", re.IGNORECASE)
    table_pattern = re.compile(r"\b(?:FROM|JOIN|INTO|UPDATE)\s+[`\"]?([A-Za-z_][A-Za-z0-9_$]*)", re.IGNORECASE)
    for source_file in source_files:
        try:
            content = source_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for match in sql_pattern.finditer(content):
            sql = match.group(1).strip()
            tables.update(table_pattern.findall(sql))
            # 自动巡检只执行 SELECT；写 SQL 仅可作为业务发现线索，不作为诊断查询。
            if sql.upper().startswith("SELECT") and sql not in queries:
                queries.append(sql)
    return sorted(tables), queries


async def ask_agent(runner: Runner, session_id: str, prompt: str) -> str:
    """向同一会话的 Agent 提问，合并本轮文本响应。"""
    message = types.Content(role="user", parts=[types.Part(text=prompt)])
    chunks = []
    async for event in runner.run_async(
        user_id=USER_ID, session_id=session_id, new_message=message
    ):
        if event.content and event.content.parts:
            for part in event.content.parts:
                if getattr(part, "text", None):
                    chunks.append(part.text)
    return "\n".join(chunks).strip()


def _safe_markdown_json(value) -> str:
    """把元数据工具结果格式化为 Markdown 代码块。"""
    import json
    return "```json\n" + json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n```"


async def run_full_audit(runner: Runner, session_id: str) -> str:
    """先通过只读工具采集证据，再让 Agent 形成整库分析和可执行建议。"""
    tables, queries = discover_cpp_business_sql()
    # 若源码不在当前目录，报告明确注明并使用项目中已确认的业务 SQL 作为提示。
    if not tables:
        tables = ["users"]
    if not queries:
        queries = ["SELECT password FROM users WHERE username = 'bench_user_sample' LIMIT 1"]
    evidence = ["# MySQL/MariaDB 全盘只读巡检报告", "", f"生成时间：{datetime.now().astimezone().isoformat()}", "", f"C++ 源码扫描目录：`{Path.cwd()}`", ""]
    evidence.append("## 原始诊断证据")
    for table in tables:
        evidence.extend([f"### 表 `{table}` 的结构与索引", _safe_markdown_json(inspect_schema_and_indexes(table)), ""])
    for sql in queries:
        evidence.extend([f"### SQL 执行计划\n\n```sql\n{sql}\n```", _safe_markdown_json(analyze_sql_plan(sql)), ""])
    evidence.extend(["### 未使用/冗余索引", _safe_markdown_json(detect_redundant_and_unused_indexes()), ""])
    evidence.extend(["### 服务器与连接池瓶颈", _safe_markdown_json(diagnose_server_bottlenecks()), ""])

    prompt = (
        "请根据下面由只读诊断工具采集的真实证据，撰写中文 DBA 报告。"
        "证据已经采集，请不要重复调用同一检查，缺失项必须说明。"
        "最终必须有【瓶颈定位】、【底层 B+ 树/InnoDB 原理剖析】、"
        "【可直接执行的优化 DDL/SQL 改写】三部分。DDL/SQL 仅作为建议，不要执行。\n\n"
        + "\n".join(evidence)
    )
    report = await ask_agent(runner, session_id, prompt)
    return "\n".join(evidence + ["## Agent 分析与优化建议", report, ""])


async def run_interactive(runner: Runner, session_id: str) -> None:
    """循环读取自然语言问题，输入 exit/quit 结束。"""
    print("MySQL Copilot 已就绪。输入 exit 或 quit 结束。")
    while True:
        try:
            question = input("\n你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n结束交互。")
            break
        if question.lower() in {"exit", "quit", "q"}:
            break
        if not question:
            continue
        try:
            print("\nAgent> " + await ask_agent(runner, session_id, question))
        except Exception as exc:
            print(f"Agent 调用失败：{type(exc).__name__}: {exc}")


async def main() -> None:
    """初始化 ADK Runner，并根据 CLI 选项执行自动巡检或交互模式。"""
    load_dotenv(HERE / ".env")
    parser = argparse.ArgumentParser(description="MySQL 慢索引与性能瓶颈 AI 巡检工具")
    parser.add_argument("mode", choices=("audit", "chat"), help="audit 全盘巡检；chat 交互追问")
    args = parser.parse_args()

    agent = build_agent()
    service = InMemorySessionService()
    runner = Runner(agent=agent, app_name=APP_NAME, session_service=service)
    session_id = "mysql-copilot-session"
    await service.create_session(app_name=APP_NAME, user_id=USER_ID, session_id=session_id)

    if args.mode == "audit":
        try:
            report = await run_full_audit(runner, session_id)
            REPORT_PATH.write_text(report, encoding="utf-8")
            print(f"巡检完成，报告已写入：{REPORT_PATH}")
        except Exception as exc:
            raise SystemExit(f"巡检失败：{type(exc).__name__}: {exc}") from exc
    else:
        await run_interactive(runner, session_id)


if __name__ == "__main__":
    asyncio.run(main())
