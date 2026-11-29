"""Google ADK 可调用的 MySQL/MariaDB 只读诊断工具。

安全设计：每个查询都经过 SQL 白名单校验，连接启动只读事务，并且建议
使用仅授予 SELECT/SHOW VIEW/PROCESS 权限的数据库账号作为第二道防线。
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

import pymysql
from dotenv import load_dotenv

load_dotenv()

# 拦截写操作、权限变更、存储过程调用及多语句。对工具允许执行的查询，
# 白名单限制第一关键字，危险关键字扫描再作为纵深防护。
_FORBIDDEN = re.compile(
    r"\b(DROP|DELETE|UPDATE|INSERT|ALTER|TRUNCATE|REPLACE|CREATE|RENAME|"
    r"GRANT|REVOKE|CALL|LOAD|OUTFILE|DUMPFILE|LOCK|UNLOCK|HANDLER|"
    r"ANALYZE\s+TABLE|OPTIMIZE\s+TABLE|REPAIR\s+TABLE)\b",
    re.IGNORECASE,
)
_ALLOWED_START = re.compile(r"^\s*(SELECT|SHOW|EXPLAIN)\b", re.IGNORECASE)
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")


def _safe_sql(sql: str) -> str:
    """校验查询类型、危险关键字和语句分隔符，然后返回去除首尾空白的 SQL。"""
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError("SQL 不能为空")
    normalized = sql.strip()
    # 当前接口只接受单条 SQL，不允许注释绕过校验或拼接第二条语句。
    if ";" in normalized or "--" in normalized or "/*" in normalized or "#" in normalized:
        raise ValueError("只允许单条、不含注释的只读 SQL")
    if not _ALLOWED_START.match(normalized):
        raise ValueError("只允许 SELECT、SHOW、EXPLAIN 查询")
    if _FORBIDDEN.search(normalized):
        raise ValueError("检测到禁止的写操作或管理语句")
    return normalized


def _connect():
    """建立数据库连接并在连接层启用只读事务。"""
    database = os.getenv("DB_NAME", "webserver_db")
    if not database:
        raise ValueError("DB_NAME 不能为空")
    user = os.getenv("DB_USER", "").strip()
    password = os.getenv("DB_PASSWORD", "")
    if not user:
        raise ValueError("缺少 DB_USER，请在 .env 中配置专用只读数据库账号")
    if not password:
        raise ValueError("缺少 DB_PASSWORD，请在 .env 中配置数据库密码")
    connection = pymysql.connect(
        host=os.getenv("DB_HOST", "127.0.0.1"),
        port=int(os.getenv("DB_PORT", "3306")),
        user=user,
        password=password,
        database=database,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=8,
        read_timeout=20,
        write_timeout=20,
        autocommit=False,
    )
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET SESSION TRANSACTION READ ONLY")
        connection.begin()
    except Exception:
        connection.close()
        raise
    return connection


def _query(sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """通用只读查询执行器，异常信息转为适合 Agent 消化的结构。"""
    _safe_sql(sql)
    connection = _connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            return list(cursor.fetchall())
    finally:
        connection.rollback()
        connection.close()


def _json_safe(value: Any) -> Any:
    """将 Decimal、bytes 等驱动返回类型转换为 JSON 可序列化值。"""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if hasattr(value, "item"):
        try:
            return value.item()
        except Exception:
            pass
    return value


def inspect_schema_and_indexes(table_name: str) -> dict[str, Any]:
    """读取表定义、列类型/字符集和索引列顺序/基数。"""
    if not _IDENTIFIER.fullmatch(table_name or ""):
        return {"error": "表名格式不合法，仅允许普通标识符"}
    try:
        create_rows = _query(f"SHOW CREATE TABLE `{table_name}`")
        index_rows = _query(f"SHOW INDEX FROM `{table_name}`")
        column_rows = _query(
            "SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, CHARACTER_SET_NAME, "
            "COLLATION_NAME, COLUMN_KEY, EXTRA FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION",
            (os.getenv("DB_NAME", "webserver_db"), table_name),
        )
        indexes: dict[str, dict[str, Any]] = {}
        for row in index_rows:
            name = row.get("Key_name")
            indexes.setdefault(name, {
                "unique": not bool(row.get("Non_unique")),
                "type": row.get("Index_type"),
                "cardinality": row.get("Cardinality"),
                "columns": [],
            })["columns"].append({
                "sequence": row.get("Seq_in_index"),
                "column": row.get("Column_name"),
                "sub_part": row.get("Sub_part"),
                "collation": row.get("Collation"),
            })
        for item in indexes.values():
            item["columns"].sort(key=lambda col: col["sequence"] or 0)
        return {
            "database": os.getenv("DB_NAME", "webserver_db"),
            "table": table_name,
            "create_table": _json_safe(create_rows[0]) if create_rows else None,
            "columns": [{key: _json_safe(value) for key, value in row.items()} for row in column_rows],
            "indexes": indexes,
        }
    except Exception as exc:
        return {"error": f"读取表结构失败：{type(exc).__name__}: {exc}"}


def _walk_plan(value: Any, findings: list[dict[str, Any]]) -> None:
    """递归检查 MySQL/MariaDB JSON 执行计划中的表访问节点。"""
    if isinstance(value, dict):
        if any(key in value for key in ("table_name", "access_type", "access_type")):
            access = str(value.get("access_type", "")).upper()
            extra = str(value.get("Extra", "")).lower()
            using_index = value.get("using_index") is True
            findings.append({
                "table": value.get("table_name"),
                "access_type": access or None,
                "full_table_scan": access == "ALL",
                "key": value.get("key"),
                "possible_keys": value.get("possible_keys"),
                "estimated_rows": value.get("rows", value.get("rows_examined_per_scan")),
                "using_filesort": bool(value.get("using_filesort")) or "using filesort" in extra,
                "using_temporary": bool(value.get("using_temporary_table")) or "using temporary" in extra,
                # 二级索引访问、但不是覆盖索引且需取出查询列，提示可能发生回表。
                "possible_row_lookup": bool(value.get("key")) and not using_index,
                "using_index": using_index,
            })
        for child in value.values():
            _walk_plan(child, findings)
    elif isinstance(value, list):
        for child in value:
            _walk_plan(child, findings)


def analyze_sql_plan(sql: str) -> dict[str, Any]:
    """对只读 SELECT 执行 EXPLAIN FORMAT=JSON 并提取关键风险信号。"""
    try:
        query = _safe_sql(sql)
        if not re.match(r"^\s*SELECT\b", query, re.IGNORECASE):
            raise ValueError("执行计划工具只接受 SELECT 语句")
        rows = _query("EXPLAIN FORMAT=JSON " + query)
        raw = next(iter(rows[0].values())) if rows else None
        plan = json.loads(raw) if isinstance(raw, str) else raw
        findings: list[dict[str, Any]] = []
        _walk_plan(plan, findings)
        return {"sql": query, "findings": findings, "plan": plan}
    except Exception as exc:
        return {"error": f"分析 SQL 执行计划失败：{type(exc).__name__}: {exc}"}


def detect_redundant_and_unused_indexes() -> dict[str, Any]:
    """优先读取 sys 视图；不可用时以 information_schema 最左前缀关系降级。"""
    try:
        unused = _query("SELECT * FROM sys.schema_unused_indexes")
        redundant = _query("SELECT * FROM sys.schema_redundant_indexes")
        return {"source": "sys", "unused_indexes": unused, "redundant_indexes": redundant}
    except Exception as sys_error:
        try:
            rows = _query(
                "SELECT TABLE_SCHEMA, TABLE_NAME, INDEX_NAME, NON_UNIQUE, SEQ_IN_INDEX, "
                "COLUMN_NAME, SUB_PART FROM information_schema.STATISTICS "
                "WHERE TABLE_SCHEMA = %s ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX",
                (os.getenv("DB_NAME", "webserver_db"),),
            )
            grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
            for row in rows:
                grouped.setdefault((row["TABLE_NAME"], row["INDEX_NAME"]), []).append(row)
            candidates = []
            for (table, index), parts in grouped.items():
                columns = [part["COLUMN_NAME"] for part in parts]
                for (other_table, other_index), other_parts in grouped.items():
                    if (table, index) == (other_table, other_index) or table != other_table:
                        continue
                    other_columns = [part["COLUMN_NAME"] for part in other_parts]
                    if len(columns) > len(other_columns) and columns[:len(other_columns)] == other_columns:
                        candidates.append({
                            "table": table,
                            "candidate_redundant_index": index,
                            "covered_by_left_prefix_of": other_index,
                            "columns": columns,
                        })
            return {
                "source": "information_schema fallback",
                "unused_indexes": "无法从系统视图可靠判断（需 Performance Schema 统计）",
                "redundant_index_candidates": candidates,
                "sys_view_error": f"{type(sys_error).__name__}: {sys_error}",
                "caveat": "最左前缀仅代表候选冗余；唯一性、排序方向、前缀索引和业务负载必须人工复核。",
            }
        except Exception as fallback_error:
            return {"error": f"系统视图及降级检查均失败：{fallback_error}", "sys_view_error": str(sys_error)}


def diagnose_server_bottlenecks() -> dict[str, Any]:
    """读取缓冲池、连接池、慢日志配置及当前活动会话并计算诊断指标。"""
    try:
        status_names = (
            "Innodb_buffer_pool_read_requests", "Innodb_buffer_pool_reads",
            "Threads_connected", "Threads_created", "Connections", "Uptime",
        )
        status: dict[str, str] = {}
        for name in status_names:
            rows = _query("SHOW GLOBAL STATUS LIKE %s", (name,))
            if rows:
                status[str(rows[0].get("Variable_name"))] = str(rows[0].get("Value"))
        variables: dict[str, str] = {}
        for name in ("max_connections", "slow_query_log", "long_query_time", "version", "version_comment"):
            rows = _query("SHOW VARIABLES LIKE %s", (name,))
            if rows:
                variables[str(rows[0].get("Variable_name"))] = str(rows[0].get("Value"))
        processlist = _query("SHOW FULL PROCESSLIST")
        # 不输出 SQL 正文，避免把会话参数或敏感业务文本写进 Agent 上下文。
        active_sessions = [
            {key: row.get(key) for key in ("Id", "User", "Host", "db", "Command", "Time", "State")}
            for row in processlist if str(row.get("Command", "")).upper() != "SLEEP"
        ]
        requests = int(status.get("Innodb_buffer_pool_read_requests", 0))
        disk_reads = int(status.get("Innodb_buffer_pool_reads", 0))
        connected = int(status.get("Threads_connected", 0))
        maximum = int(variables.get("max_connections", 0))
        pool_size = int(os.getenv("CPP_POOL_SIZE", "10"))
        threads_created = int(status.get("Threads_created", 0))
        connections = int(status.get("Connections", 0))
        return {
            "database": os.getenv("DB_NAME", "webserver_db"),
            "status": status,
            "variables": variables,
            "derived": {
                "buffer_pool_hit_rate_percent": round((1 - disk_reads / requests) * 100, 4) if requests else None,
                "connection_usage_percent": round(connected / maximum * 100, 2) if maximum else None,
                "cpp_pool_size_configured": pool_size,
                "threads_created_per_connection": round(threads_created / connections, 6) if connections else None,
                "active_non_sleep_sessions": active_sessions,
                "active_session_count": len(active_sessions),
            },
            "limitations": [
                "C++ 源码连接池配置为 10；此环境变量仅用于横向比较，不代表实时连接池占用。",
                "Threads_created 与 Connections 是服务器启动以来累计值，应结合 Uptime 和采样窗口解释。",
                "当前活动会话是瞬时快照，缺少 PROCESS 权限时会返回错误。",
            ],
        }
    except Exception as exc:
        return {"error": f"服务器瓶颈诊断失败：{type(exc).__name__}: {exc}"}
