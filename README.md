# MySQL Copilot：只读性能诊断 Agent

一个面向 MySQL / MariaDB 的 Python 诊断项目。它使用 Google ADK 编排 Agent，通过 LiteLLM 接入 OpenRouter 模型，并调用只读数据库工具收集表结构、索引、执行计划和服务器状态，辅助定位慢查询与索引问题。

项目提供两种运行方式：自动巡检会采集诊断证据并生成 Markdown 报告；交互模式允许用自然语言继续提问。Agent 输出的 DDL 和 SQL 是供人工评估的建议，不会由工具自动执行。

## 项目背景与核心问题

慢查询往往同时受到访问路径、索引设计、数据分布和服务器状态影响。仅凭 SQL 文本很难判断瓶颈。本项目围绕真实的数据库元数据与 `EXPLAIN FORMAT=JSON` 结果，提供可追溯的诊断输入，重点辅助检查：

- 查询是否出现全表扫描、估算扫描行数过多、临时表或 filesort。
- 现有索引的列顺序、基数和最左前缀关系是否值得进一步复核。
- 缓冲池、连接数、慢日志配置和当前活动会话是否显示出值得关注的信号。

诊断结果是辅助分析，不代替压测、业务查询统计或 DBA 审核。索引基数和执行计划估算存在局限；删除索引或应用改写前应结合实际负载验证。

## 技术栈

| 组件 | 用途 |
| --- | --- |
| Python 3.10+ | Agent 运行时和自动巡检入口 |
| Google ADK | Agent 定义、工具注册与会话运行 |
| LiteLLM + OpenRouter | 模型调用与模型配置 |
| PyMySQL | MySQL / MariaDB 只读连接 |
| python-dotenv | 从本地 `.env` 加载配置 |
| MySQL / MariaDB | 提供 Schema、索引、执行计划和状态信息 |

## 架构与工作流

```text
┌───────────────────────────┐
│ 用户 SQL / 自然语言问题   │
└─────────────┬─────────────┘
              │
              ▼
┌───────────────────────────┐
│ Google ADK Agent          │
│ LiteLLM → OpenRouter 模型 │
└─────────────┬─────────────┘
              │ Tool Calling（按需调度只读工具）
              ▼
┌───────────────────────────┐
│ db_tools.py               │
│ Schema / 索引 / EXPLAIN   │
│ 服务器状态 / 活动会话     │
└─────────────┬─────────────┘
              │ 证据与风险信号
              ▼
┌───────────────────────────┐
│ 瓶颈定位与原理说明        │
│ 索引建议 / SQL 改写建议   │
└─────────────┬─────────────┘
              │
       ┌──────┴──────┐
       ▼             ▼
  终端交互回答   Markdown 巡检报告
```

数据库工具只接受 `SELECT`、`SHOW`、`EXPLAIN` 等白名单读取查询，拒绝写操作关键字、注释和多语句，并在连接层启用只读事务。建议再使用权限最小化的专用数据库账号；进程列表检查可能需要额外的 `PROCESS` 权限。DDL/SQL 优化建议仅展示给用户，不会执行。

## 核心文件

| 文件 | 职责 |
| --- | --- |
| `agent.py` | 定义 DBA 诊断指令、从环境变量读取模型配置，并将只读诊断函数注册为 ADK Agent 工具。 |
| `db_tools.py` | 建立只读 MySQL/MariaDB 连接，检查 SQL 白名单，读取 Schema 与索引、解析 JSON 执行计划、检查索引候选及服务器状态。 |
| `run_audit.py` | 提供 `audit` 自动巡检和 `chat` 交互入口；自动模式扫描当前工作目录下的 C++ 源码以发现表名和 SELECT，并生成巡检报告。 |
| `.env.example` | 提供不含真实凭据的环境变量模板。复制为本地 `.env` 后填写配置。 |
| `requirements.txt` | 声明项目运行依赖。 |

## 快速启动

以下命令适用于 Windows PowerShell，并假设命令在项目目录中执行：

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

编辑 `.env`，填入自己的 OpenRouter API Key，以及数据库连接信息。请配置专用的只读 MySQL 账号和密码，不要将真实凭据写入 `.env.example` 或提交 `.env`。

### 自动巡检

```powershell
python run_audit.py audit
```

`audit` 会扫描**当前工作目录**中的 `.cpp`、`.cc`、`.h`、`.hpp` 文件，提取 SQL 涉及的表名和 `SELECT` 语句，再用只读工具采集证据并请求 Agent 生成报告。报告写入项目目录的 `mysql_audit_report.md`，该本地输出已由 `.gitignore` 忽略。若当前目录找不到 C++ 文件或 SELECT，程序会使用内置的 `users` 表和示例查询作为诊断提示；请确认目标数据库中存在对应表。

### 交互式提问

```powershell
python run_audit.py chat
```

在 `你>` 提示符后输入问题；输入 `exit`、`quit` 或 `q` 结束会话。Agent 会根据问题自行选择已注册的只读工具。

## 诊断工具

- `inspect_schema_and_indexes(table_name)`：读取建表定义、字段类型/字符集及索引列顺序、基数等信息。
- `analyze_sql_plan(sql)`：仅对 `SELECT` 执行 `EXPLAIN FORMAT=JSON`，提取访问类型、估算行数、filesort、临时表和潜在回表信号。
- `detect_redundant_and_unused_indexes()`：优先查询 `sys` 视图；不可用时根据 `information_schema` 的最左前缀关系给出冗余候选。静态结构无法可靠确认未使用索引。
- `diagnose_server_bottlenecks()`：读取缓冲池、连接数、慢日志配置和活动会话摘要；不会把活动 SQL 正文写入 Agent 上下文。

缓冲池命中率、连接线程创建比例是服务器启动以来的累计值，活动会话是瞬时快照，应结合运行时长、采样窗口和业务峰值理解。

## 运行效果演示

<!-- TODO: 将终端截图放入 docs/images/，并用 Markdown 图片语法替换此占位文字。 -->

> 截图占位：在此展示 `python run_audit.py audit` 或 `python run_audit.py chat` 的终端运行效果。
