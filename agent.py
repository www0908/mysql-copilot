"""ADK DBA Agent：通过 OpenRouter/LiteLLM 调用模型，并提供只读数据库工具。"""

from __future__ import annotations

import os

from dotenv import load_dotenv
from google.adk.agents import Agent
from google.adk.models.lite_llm import LiteLlm

from db_tools import (
    analyze_sql_plan,
    detect_redundant_and_unused_indexes,
    diagnose_server_bottlenecks,
    inspect_schema_and_indexes,
)

load_dotenv()

MODEL_NAME = os.getenv("MODEL_NAME", "openrouter/google/gemini-2.5-pro")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")

DBA_INSTRUCTION = """
你是一名严谨的 MySQL/MariaDB DBA 性能诊断专家。

必须遵循以下流程：
1. 在作出结论前，必须调用工具获取真实数据库元数据、索引或执行计划；严禁凭空猜测。
2. 先识别工具返回的错误、权限不足和版本差异；数据不足时明确写出未知项，不把假设说成事实。
3. 涉及索引建议时解释 B+ 树查找、最左前缀、选择性、覆盖索引/回表、InnoDB 聚簇索引等相关原理。
4. 最终回答必须包含且仅需围绕以下三部分组织：
   【瓶颈定位】列出证据、影响和置信度。
   【底层 B+ 树/InnoDB 原理剖析】解释该证据为何导致性能问题。
   【可直接执行的优化 DDL/SQL 改写】给出可复制的 SQL，并说明适用前提、风险和回滚 SQL。
5. DDL/SQL 只能作为建议文本展示，绝不通过工具执行。数据库工具只读。
6. 不要回显密码、连接凭据或进程列表中的 SQL 正文。
""".strip()


def build_agent() -> Agent:
    """创建 Agent；缺少 OpenRouter 凭据时清楚报错。"""
    if not OPENROUTER_API_KEY:
        raise RuntimeError("缺少 OPENROUTER_API_KEY，请在 .env 中配置")
    model = LiteLlm(
        model=MODEL_NAME,
        api_key=OPENROUTER_API_KEY,
        api_base="https://openrouter.ai/api/v1",
    )
    return Agent(
        name="mysql_performance_dba",
        model=model,
        description="只读分析 MySQL/MariaDB 表结构、索引、执行计划和服务器瓶颈",
        instruction=DBA_INSTRUCTION,
        tools=[
            inspect_schema_and_indexes,
            analyze_sql_plan,
            detect_redundant_and_unused_indexes,
            diagnose_server_bottlenecks,
        ],
    )


root_agent = build_agent()
