"""标准取数场景 · 最小保存契约（配置写入 + SQL 校验 + canonical 页面投影）。

职责边界
--------
* **配置真源**仍是 PostgreSQL `analytics` schema；本模块只补齐 scenario 及其最小依赖
  （fact / fact_table / binding / scenario_fact），不改指标/字段/维度语义；
* **页面**只同步 canonical 的三类投影页：`analytics/scenario/<scenario_id>`、
  `analytics/fact/<fact.code>`、`agent/mcpservice/<service_name>`；
* **相似度**只比较配置表里的 active scenario（SQL 指纹 + 名称/意图分数），
  **不用页面相似度建页或合并页**；
* **清理**只回报 `cleanup.legacy_slugs`；硬删交给既有 `audit_purge(slugs=...)`，
  本模块不新增清理工具。

SQL 校验边界（2026-12-08 决策）
-------------------------------
本模块**只做 SQL 语法与本地配置校验**：不调用、也不要求外部只读 MCP 的 `run_select`，
不解析 `platform_service_id` / `platform_service_name` / `service_url`，不需要外部
`service_id`。SQL 是否可执行由 **agent** 用场景绑定 MCP 的 `run_select` 实际执行；
本模块只回执 `sql_syntax_ok` / `sql_executed=false` / `requires_run_select=true` /
`sql_hash`。调用方可选传 `sql_execution`（agent 的执行回执），**仅用于审计与
`sql_hash` 匹配**，本模块既不回放也不据此放松校验。

`fact_table` 主表口径
----------------------
历史库用 `is_primary boolean`，新库用 `role text`（primary/secondary/detail）。
写入前读 `information_schema` 判断实际列：两列都在就同时写、保持一致；只有一列就只写它。
读取用 `primary_role(row)`：优先 `role`，否则把 `is_primary` 归一成 primary/secondary。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import ke_analytics  # noqa: E402
import ke_db  # noqa: E402

SCENARIO_PAGE_PREFIX = "analytics/scenario/"
SCENARIO_PAGE_TYPE = "analytics:StandardQueryScenario"
SCENARIO_TITLE_PREFIX = "标准取数场景："

# 相似度阈值（只用于配置表 scenario；页面相似度不参与）
SCENARIO_MATCH_UPDATE = 0.82
SCENARIO_MATCH_AMBIGUOUS = 0.55
SCENARIO_MATCH_MARGIN = 0.08

FACT_ROLE_PRIMARY = "primary"
FACT_ROLE_SECONDARY = "secondary"
FACT_ROLES = (FACT_ROLE_PRIMARY, FACT_ROLE_SECONDARY, "detail")


def _s(value: Any) -> str:
    return "" if value is None else str(value)


def _q(value: Any) -> str:
    return ke_db.sql_str(_s(value))


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return _s(value).strip().lower() not in ("0", "false", "no", "off", "")


def _ident(text: Any, fallback: str = "item") -> str:
    value = re.sub(r"[^a-z0-9_]+", "_", _s(text).lower()).strip("_")
    if not value:
        return fallback
    if value[0].isdigit():
        value = "c_" + value
    return value or fallback


def normalize_sql(sql: Any) -> str:
    """去注释、折叠空白、忽略大小写与结尾分号；字符串字面量保留内容。"""
    text = _s(sql)
    out: list[str] = []
    i, quote = 0, ""
    while i < len(text):
        ch = text[i]
        if quote:
            out.append(ch)
            if ch == quote:
                if i + 1 < len(text) and text[i + 1] == quote:   # SQL 双写转义
                    out.append(text[i + 1])
                    i += 2
                    continue
                quote = ""
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if text.startswith("--", i):
            j = text.find("\n", i)
            i = len(text) if j < 0 else j
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = len(text) if j < 0 else j + 2
            continue
        out.append(ch)
        i += 1
    return re.sub(r"\s+", " ", "".join(out)).strip().rstrip(";").strip().lower()


def sql_fingerprint(sql: Any) -> str:
    """normalize_sql 的 sha256（exact SQL 比较用；不依赖页面/标题）。"""
    return hashlib.sha256(normalize_sql(sql).encode("utf-8")).hexdigest()


def parse_fact_table(value: Any) -> list[dict]:
    """把 `fact_table` 入参统一成 `[{source_schema, source_table, table_id, role, grain_keys}]`。

    兼容：`"schema.table"` / `"table"` / `{"schema","table",...}` / 上述的列表。
    """
    items = value if isinstance(value, (list, tuple)) else [value]
    out: list[dict] = []
    for item in items:
        if item in (None, "", {}):
            continue
        if isinstance(item, dict):
            schema = _s(item.get("source_schema") or item.get("schema")).strip()
            table = _s(item.get("source_table") or item.get("table")).strip()
            table_id = _s(item.get("table_id")).strip()
            grain_keys = item.get("grain_keys") or item.get("grain") or []
            if isinstance(grain_keys, str):
                grain_keys = [x for x in re.split(r"[,+]", grain_keys) if x.strip()]
            role = _s(item.get("role")).strip().lower()
            if not role and item.get("is_primary") not in (None, ""):
                role = FACT_ROLE_PRIMARY if _as_bool(item.get("is_primary")) else FACT_ROLE_SECONDARY
        else:
            schema, table = "", _s(item).strip()
            if "." in table:
                schema, table = table.split(".", 1)
            table_id, grain_keys, role = "", [], ""
        if not table:
            continue
        out.append({"source_schema": schema.strip(), "source_table": table.strip(),
                    "table_id": table_id, "role": role if role in FACT_ROLES else "",
                    "grain_keys": [str(x).strip() for x in grain_keys if str(x).strip()]})
    return out


_FACT_TABLE_COLUMNS: dict = {}


def fact_table_columns(refresh: bool = False) -> dict:
    """`analytics.fact_table` 实际列探测 → `{role, is_primary, columns}`（进程内缓存）。

    兼容两个版本：旧库 `is_primary`，新库 `role`。探测失败时按旧库口径兜底
    （真正写库时仍会由 DB 报错，不静默猜）。
    """
    if _FACT_TABLE_COLUMNS and not refresh:
        return dict(_FACT_TABLE_COLUMNS)
    cols: set[str] = set()
    try:
        rows = ke_db.psql_csv(
            "SELECT column_name FROM information_schema.columns "
            " WHERE table_schema='analytics' AND table_name='fact_table'")
        cols = {_s(r.get("column_name")).lower() for r in rows if r.get("column_name")}
    except Exception:  # noqa: BLE001  离线/无库场景：静态测试会显式传 columns
        cols = set()
    if not cols:
        info = {"role": False, "is_primary": True, "columns": ["is_primary"]}
    else:
        info = {"role": "role" in cols, "is_primary": "is_primary" in cols,
                "columns": sorted(cols)}
    _FACT_TABLE_COLUMNS.update(info)
    return dict(info)


def primary_role(row: Any) -> str:
    """把 fact_table 行归一成 primary/secondary/detail（兼容 role 与 is_primary）。"""
    row = row if isinstance(row, dict) else {}
    role = _s(row.get("role")).strip().lower()
    if role in FACT_ROLES:
        return role
    return FACT_ROLE_PRIMARY if _as_bool(row.get("is_primary")) else FACT_ROLE_SECONDARY


def primary_tables(rows: list[dict]) -> list[dict]:
    return [row for row in (rows or []) if primary_role(row) == FACT_ROLE_PRIMARY]


def _fact_table_upsert_sql(data: dict, columns: dict | None = None) -> str:
    """生成 fact_table upsert；按实际列写 `role` / `is_primary`（可同时写）。"""
    data = dict(data or {})
    cols = dict(columns or fact_table_columns())
    role = _s(data.get("role")).strip().lower()
    if role not in FACT_ROLES:
        role = primary_role(data)
    names = ["fact_id", "table_id", "source_schema", "source_table"]
    values = [_q(data.get("fact_id")), _q(data.get("table_id")),
              _q(data.get("source_schema")), _q(data.get("source_table"))]
    updates: list[str] = []
    if cols.get("role"):
        names.append("role")
        values.append(_q(role))
        updates.append("role=EXCLUDED.role")
    if cols.get("is_primary"):
        names.append("is_primary")
        values.append("true" if role == FACT_ROLE_PRIMARY else "false")
        updates.append("is_primary=EXCLUDED.is_primary")
    names += ["grain_keys", "sort_order", "status"]
    values += [ke_db.sql_json(data.get("grain_keys") or []),
               str(int(data.get("sort_order") or 0)), _q(data.get("status") or "active")]
    updates += ["source_schema=EXCLUDED.source_schema",
                "source_table=EXCLUDED.source_table",
                "grain_keys=EXCLUDED.grain_keys",
                "sort_order=EXCLUDED.sort_order",
                "status=EXCLUDED.status"]
    return ("INSERT INTO analytics.fact_table (%s) VALUES (%s) "
            "ON CONFLICT (fact_id, table_id) DO UPDATE SET %s;"
            % (", ".join(names), ", ".join(values), ", ".join(updates)))


# ---------------------------------------------------------------------------
# 本地配置校验：服务解析（不调用任何外部 MCP）
# ---------------------------------------------------------------------------
def _analytics_service_rows(name: str = "", service_id: str = "") -> list[dict]:
    where = ("service_id=%s" % _q(service_id)) if service_id \
        else ("service_name=%s" % _q(name))
    return ke_db.psql_csv(
        "SELECT service_id, service_name, database_type, status FROM analytics.mcp_service "
        " WHERE %s AND status='active' ORDER BY service_id LIMIT 3" % where)


def resolve_service(service_name: str = "", service_id: str = "", *,
                    allow_missing: bool = False, with_platform: bool = True) -> dict:
    """解析 analytics 本地服务；平台 MCP 服务只是可选只读信息，**不再阻断保存**。

    - `service_name` 可匹配 `analytics.mcp_service.service_name`，也可匹配平台
      `mcp_services.name`（再反查同名 analytics 服务）；`service_id` 只认 analytics 主键；
    - `allow_missing=True` 时"没给服务"不算错误（场景仍可保存，只是跳过 binding/服务页）；
      显式给了但本地配置查不到仍 fail closed（配置错误不该静默写库）；
    - `with_platform=False` 完全不读平台 `mcp_services`（scenario_save 用这个口径：
      不依赖 platform_service_id / platform_service_name / service_url）。
    """
    name, sid = _s(service_name).strip(), _s(service_id).strip()
    if not name and not sid:
        if not allow_missing:
            return {"ok": False, "error": "service_required",
                    "hint": "service_name 或 service_id 必须给一个（analytics.mcp_service）"}
        return {"ok": True, "service": {}, "platform": {}, "optional": True,
                "warnings": ["service_not_provided: 未提供 service_name/service_id，"
                             "跳过 binding 与服务页；场景仍可保存"]}
    rows = _analytics_service_rows(service_id=sid) if sid else _analytics_service_rows(name=name)
    if not rows and name:
        # WeKnora display names may normalize underscores (`dsdf_mcp` ↔
        # `dsdfmcp`). Only normalized exact matching is allowed here.
        normalized = re.sub(r"[^a-z0-9]", "", name.lower())
        rows = ke_db.psql_csv(
            "SELECT service_id, service_name, database_type, status "
            "  FROM analytics.mcp_service "
            " WHERE status='active' AND lower(replace(service_name, '_', ''))=%s "
            " ORDER BY service_id LIMIT 3" % _q(normalized))
    if not rows:
        return {"ok": False, "error": "service_not_found",
                "service_name": name, "service_id": sid,
                "hint": "analytics.mcp_service 没有匹配的 active 服务；先登记服务或省略服务参数"}
    if len(rows) > 1:
        return {"ok": False, "error": "service_ambiguous",
                "service_name": name, "service_id": sid,
                "candidates": [{"service_id": r.get("service_id"),
                                "service_name": r.get("service_name")} for r in rows],
                "hint": "同名服务多个；请改用 service_id"}
    svc = dict(rows[0])
    warnings: list[str] = []
    platform: dict = {}
    if with_platform:
        try:
            rows = ke_db.psql_csv(
                "SELECT id, name, url, enabled FROM mcp_services "
                " WHERE deleted_at IS NULL AND name=%s ORDER BY created_at DESC LIMIT 1"
                % _q(svc.get("service_name")))
        except Exception as exc:  # noqa: BLE001  离线/平台库不可用：只记 warning
            rows = []
            warnings.append("platform_service_lookup_failed: %s" % str(exc)[:200])
        if rows:
            row = dict(rows[0])
            platform = {"id": _s(row.get("id")), "name": _s(row.get("name")),
                        "url": _s(row.get("url")),
                        "enabled": _as_bool(row.get("enabled"), True)}
            svc["platform_service_id"] = platform["id"]
            svc["platform_service_name"] = platform["name"]
            if not platform["enabled"]:
                warnings.append("platform_service_disabled: 平台 MCP 服务未启用；"
                                "本工具不执行 SQL，不阻断保存")
        else:
            warnings.append("platform_service_not_found: 平台 mcp_services 没有同名行；"
                            "本工具不执行 SQL，不阻断保存")
    return {"ok": True, "service": svc, "platform": platform,
            "optional": False, "warnings": warnings}


# ---------------------------------------------------------------------------
# SQL 语法（本地静态）：不连库、不执行；执行交给 agent
# ---------------------------------------------------------------------------
SQL_READONLY_PREFIXES = ("select", "with")
SQL_FORBIDDEN_PREFIXES = (
    "insert", "update", "delete", "merge", "create", "alter", "drop", "truncate",
    "grant", "revoke", "copy", "call", "execute", "vacuum", "analyze", "set",
    "begin", "commit", "rollback", "savepoint", "lock", "do", "refresh", "comment")
_DML_DDL_PATTERN = re.compile(
    r"\b(?:insert\s+into|update\s+\S+\s+set|delete\s+from|merge\s+into"
    r"|create\s+(?:table|view|index|schema|function)|drop\s+(?:table|view|index|schema)"
    r"|alter\s+table|truncate\s+table|grant\s+\S+\s+on|revoke\s+\S+\s+on"
    r"|for\s+update)\b", re.I)


def mask_sql(sql: Any) -> tuple[str, list[str]]:
    """把字符串字面量/注释替换成等长空格（保留换行），顺带报告未闭合错误。

    语法检查只看 mask 后的文本：字面量里出现 `;`、`delete from` 不算语法错误。
    """
    text = _s(sql)
    out: list[str] = []
    errors: list[str] = []
    i, quote = 0, ""
    while i < len(text):
        ch = text[i]
        if quote:
            out.append("\n" if ch == "\n" else " ")
            if ch == quote:
                if i + 1 < len(text) and text[i + 1] == quote:   # SQL 双写转义
                    out.append(" ")
                    i += 2
                    continue
                quote = ""
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(" ")
            i += 1
            continue
        if text.startswith("--", i):
            j = text.find("\n", i)
            j = len(text) if j < 0 else j
            out.append(" " * (j - i))
            i = j
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j < 0:
                errors.append("unterminated_comment")
                out.append(" " * (len(text) - i))
                i = len(text)
                continue
            out.append(" " * (j + 2 - i))
            i = j + 2
            continue
        out.append(ch)
        i += 1
    if quote:
        errors.append("unterminated_string")
    return "".join(out), errors


def validate_sql_syntax(source_sql: Any) -> dict:
    """单条只读 SELECT/WITH 的**本地静态**语法检查（不连库、不执行）。"""
    text = _s(source_sql).strip()
    if not text:
        return {"ok": False, "sql_syntax_ok": False, "sql_executed": False,
                "requires_run_select": True, "sql_hash": sql_fingerprint(""),
                "statement": "", "errors": ["empty_sql"], "warnings": [],
                "tables": [], "tables_resolved": 0}
    body = re.sub(r"(?:\s*;)+\s*$", "", text).strip()
    masked, mask_errors = mask_sql(body)
    errors: list[str] = list(mask_errors)
    warnings: list[str] = []
    semi = masked.find(";")
    if semi >= 0:
        if masked[semi + 1:].strip():
            errors.append("multiple_statements")
        else:
            masked = masked[:semi]          # 单条语句末尾的 `;`（后面只剩注释空白）
    stripped = masked.strip()
    head = re.match(r"[a-z_]+", stripped, re.I)
    keyword = head.group(0).lower() if head else ""
    if not keyword:
        errors.append("empty_statement")
    elif keyword in SQL_FORBIDDEN_PREFIXES:
        errors.append("statement_not_allowed:%s" % keyword)
    elif keyword not in SQL_READONLY_PREFIXES:
        errors.append("unsupported_statement:%s" % keyword)
    elif keyword == "with" and not re.search(r"\bselect\b", stripped, re.I):
        errors.append("missing_select")
    if _DML_DDL_PATTERN.search(masked):
        errors.append("dml_ddl_not_allowed")
    depth = 0
    for ch in masked:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                break
    if depth != 0:
        errors.append("unbalanced_parentheses")
    tables: list[dict] = []
    try:
        import ke_semantic_sql  # noqa: PLC0415
        parsed = ke_semantic_sql.parse_sql(body)
    except Exception as exc:  # noqa: BLE001  扫描器失败不阻断语法回执
        parsed = {}
        warnings.append("sql_parse_failed: %s" % str(exc)[:200])
    else:
        tables = [{"source_schema": _s(t.get("schema")),
                   "source_table": _s(t.get("table")),
                   "keyword": _s(t.get("keyword"))}
                  for t in parsed.get("tables") or []]
        if not parsed.get("ok"):
            warnings.append("sql_parse_unsupported: %s"
                            % ",".join(_s(x) for x in parsed.get("unsupported") or []))
    result = {
        "ok": not errors, "sql_syntax_ok": not errors,
        "sql_hash": sql_fingerprint(body),
        "sql_executed": False, "requires_run_select": True,
        "statement": keyword, "errors": errors, "warnings": warnings,
        "tables": tables,
        "tables_resolved": len([t for t in tables if t.get("source_table")]),
    }
    if errors:
        result["hint"] = ("scenario_save 只做本地语法/配置校验：先修正 SQL 再保存；"
                          "可执行性由 agent 用场景绑定服务的只读查询工具实际执行确认")
    return result


def sql_execution_receipt(value: Any, sql_hash: str = "") -> dict:
    """归一 agent 提供的执行回执：**只审计 + 比对 sql_hash**，本模块不执行。

    入参可为 dict 或 JSON 字符串；无法识别时返回 `{"invalid": True}`。
    `hash_match`：`None`=回执没给 sql_hash（无法对齐），`False`=与当前 SQL 不一致。
    """
    raw: Any = value
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw)
        except Exception:  # noqa: BLE001
            return {"invalid": True, "raw": _s(value)[:200]}
    if not isinstance(raw, dict) or not raw:
        return {}
    hash_value = _s(raw.get("sql_hash") or raw.get("sqlHash") or raw.get("hash")).strip()
    match = None if not hash_value else (hash_value == _s(sql_hash))
    return {
        "source": _s(raw.get("source") or "agent"),
        "tool": _s(raw.get("tool") or "run_select"),
        "ok": _as_bool(raw.get("ok"), False),
        "sql_hash": hash_value or _s(sql_hash),
        "hash_match": match,
        "service_name": _s(raw.get("service_name") or raw.get("service")),
        "service_id": _s(raw.get("service_id")),
        "row_count": raw.get("row_count"),
        "columns": raw.get("columns") or [],
        "truncated": raw.get("truncated"),
        "executed_at": _s(raw.get("executed_at") or raw.get("at")),
        "error": _s(raw.get("error")),
        "verified_by_tool": False,
    }


def _sql_execution_state(value: Any, sql_hash: str) -> tuple[dict, bool, bool, list[str]]:
    """→ `(receipt, sql_executed, requires_run_select, warnings)`；只读回执，不做执行。"""
    receipt = sql_execution_receipt(value, sql_hash)
    warnings: list[str] = []
    if not receipt:
        return {}, False, True, warnings
    if receipt.get("invalid"):
        warnings.append("sql_execution_invalid: sql_execution 不是对象/JSON，忽略（仅审计）")
        return {}, False, True, warnings
    executed = bool(receipt.get("ok"))
    if executed and receipt.get("hash_match") is False:
        executed = False
        warnings.append("sql_execution_hash_mismatch: 回执 sql_hash 与当前 source_sql 不一致，"
                        "按未执行处理（回执仅留审计）")
    elif executed and receipt.get("hash_match") is None:
        warnings.append("sql_execution_hash_missing: 回执没有 sql_hash，无法与 source_sql 对齐"
                        "（仅审计）")
    elif not executed:
        warnings.append("sql_execution_not_ok: 回执 ok=false，按未执行处理")
    return receipt, executed, not executed, warnings


# ---------------------------------------------------------------------------
# 配置比较：只在 scenario 配置表内做（不做页面相似度）
# ---------------------------------------------------------------------------
def _active_scenarios() -> list[dict]:
    return ke_db.psql_csv(
        "SELECT scenario_id, name, description, service_id, source_locator, source_sql "
        "  FROM analytics.scenario WHERE status='active' ORDER BY scenario_id")


def compare_scenarios(rows: list[dict], *, name: str = "", intent: str = "",
                      source_sql: str = "", service_id: str = "",
                      scenario_id: str = "") -> dict:
    """配置表相似度 → `create` / `update` / `ambiguous`（纯函数）。

    - 显式 `scenario_id` 命中 ⇒ update；未命中 ⇒ create（沿用该 ID）；
    - SQL 指纹精确命中唯一 ⇒ update；多个 ⇒ ambiguous；
    - 名称/意图 3-gram 分数 ≥ 0.82 且领先 ≥ 0.08 且同一服务 ⇒ update；
      分数 ≥ 0.55 ⇒ ambiguous；其余 ⇒ create。
    **不读 wiki 页面**，也不因页面标题相似而建/并页。
    """
    rows = [row for row in (rows or []) if isinstance(row, dict)]
    sid = _s(scenario_id).strip()
    if sid:
        hit = next((r for r in rows if _s(r.get("scenario_id")) == sid), None)
        if hit:
            return {"decision": "update", "scenario_id": sid, "reason": "explicit_scenario_id",
                    "target": hit, "candidates": [hit], "margin": 1.0,
                    "requires_user_confirmation": False}
        return {"decision": "create", "scenario_id": sid, "reason": "explicit_scenario_id",
                "target": None, "candidates": [], "margin": 1.0,
                "requires_user_confirmation": False}
    fingerprint = sql_fingerprint(source_sql)
    exact = [r for r in rows if sql_fingerprint(r.get("source_sql")) == fingerprint]
    if exact:
        if len(exact) == 1:
            return {"decision": "update", "scenario_id": _s(exact[0].get("scenario_id")),
                    "reason": "exact_sql_hash", "target": exact[0],
                    "candidates": exact, "margin": 1.0,
                    "requires_user_confirmation": False}
        return {"decision": "ambiguous", "scenario_id": "",
                "reason": "exact_sql_hash_multi", "target": None,
                "candidates": exact, "margin": 0.0,
                "requires_user_confirmation": True}
    scored = []
    for row in rows:
        name_score = ke_analytics._term_score(name, _s(row.get("name")))
        intent_score = (ke_analytics._term_score(
            intent, " ".join([_s(row.get("name")), _s(row.get("description"))]))
            if _s(intent).strip() else 0.0)
        score = (0.7 * name_score + 0.3 * intent_score) if _s(intent).strip() else name_score
        scored.append({"scenario_id": row.get("scenario_id"), "name": row.get("name"),
                       "service_id": row.get("service_id"), "score": round(score, 6),
                       "service_match": _s(row.get("service_id")) == _s(service_id)})
    scored.sort(key=lambda x: (-float(x.get("score") or 0), _s(x.get("scenario_id"))))
    top = scored[0] if scored else None
    second = scored[1] if len(scored) > 1 else None
    margin = ((float(top.get("score") or 0) - float(second.get("score") or 0))
              if top and second else float((top or {}).get("score") or 0))
    if top and float(top.get("score") or 0) >= SCENARIO_MATCH_UPDATE \
            and margin >= SCENARIO_MATCH_MARGIN and top.get("service_match"):
        return {"decision": "update", "scenario_id": _s(top.get("scenario_id")),
                "reason": "name_intent_similarity", "target": top,
                "candidates": scored[:3], "margin": round(margin, 6),
                "requires_user_confirmation": False}
    if top and float(top.get("score") or 0) >= SCENARIO_MATCH_AMBIGUOUS:
        return {"decision": "ambiguous", "scenario_id": "",
                "reason": "name_intent_ambiguous", "target": None,
                "candidates": scored[:3], "margin": round(margin, 6),
                "requires_user_confirmation": True}
    return {"decision": "create", "scenario_id": "", "reason": "no_similar_scenario",
            "target": None, "candidates": scored[:3], "margin": round(margin, 6),
            "requires_user_confirmation": False}


def canonical_slug(scenario_id: str) -> str:
    return "%s%s" % (SCENARIO_PAGE_PREFIX, _s(scenario_id).strip())


# ---------------------------------------------------------------------------
# 配置写入（幂等 upsert；只有 apply 才执行）
# ---------------------------------------------------------------------------
def _row(sql: str) -> dict:
    rows = ke_db.psql_csv(sql)
    return rows[0] if rows else {}


def _load_fact(fact_id: str) -> dict:
    return _row("SELECT * FROM analytics.fact WHERE fact_id=%s LIMIT 1" % _q(fact_id))


def _find_facts_by_table(table: dict) -> list[dict]:
    where = "t.status='active' AND t.source_table=%s" % _q(table.get("source_table"))
    schema = _s(table.get("source_schema")).strip()
    if schema:
        where += " AND t.source_schema=%s" % _q(schema)
    return ke_db.psql_csv(
        "SELECT DISTINCT f.fact_id, f.code, f.name, f.grain "
        "  FROM analytics.fact_table t JOIN analytics.fact f ON f.fact_id=t.fact_id "
        " WHERE %s AND f.status='active' ORDER BY f.fact_id LIMIT 5" % where)


def _declared_grain(sql: str) -> str:
    match = re.search(r"(?im)^\s*--\s*grain\s*:\s*(.+)$", _s(sql))
    return match.group(1).strip() if match else ""


def _grain_keys(grain: str) -> list[str]:
    return [x.strip() for x in re.split(r"[,+]", _s(grain)) if x.strip()]


def _sql_tables(sql: str) -> list[dict]:
    try:
        import ke_semantic_sql  # noqa: PLC0415
        parsed = ke_semantic_sql.parse_sql(sql)
    except Exception:  # noqa: BLE001  扫描失败不阻断保存（事实表参数可显式给）
        return []
    out = []
    for table in parsed.get("tables") or []:
        if table.get("source_type") == "subquery":
            continue
        out.append({"source_schema": _s(table.get("schema")),
                    "source_table": _s(table.get("table")),
                    "table_id": "", "role": "", "grain_keys": [],
                    "from": table.get("keyword") == "from"})
    return out


def _fact_code(table: str) -> str:
    code = re.sub(r"_(fact|facts|view)$", "", _s(table), flags=re.I)
    return _ident(code, "fact")


def _fact_defaults(fact_table: dict, fact_name: str = "", grain: str = "",
                   source_sql: str = "") -> dict:
    table = _s(fact_table.get("source_table") or fact_table.get("table"))
    code = _fact_code(table)
    return {"fact_id": "fact_%s" % code, "code": code,
            "name": fact_name or table or code,
            "grain": grain or _declared_grain(source_sql) or "row",
            "description": ""}


def _ensure_fact(fact_id: str = "", fact_name: str = "", fact_table: Any = None,
                 grain: str = "", source_sql: str = "", apply: bool = False) -> dict:
    """解析/补齐事实对象；不写指标字段。返回 `{ok,fact_id,code,name,grain,action}`。"""
    tables = parse_fact_table(fact_table)
    warnings: list[str] = []
    fid = _s(fact_id).strip()
    row = _load_fact(fid) if fid else {}
    if not row and not fid:
        for table in tables[:1]:
            hits = _find_facts_by_table(table)
            if len(hits) > 1:
                return {"ok": False, "error": "fact_ambiguous", "candidates": hits,
                        "hint": "多个事实共享该事实表；请显式传 fact_id"}
            if len(hits) == 1:
                row = _load_fact(_s(hits[0].get("fact_id")))
                break
    if not tables and row:
        tables = [{"source_schema": _s(t.get("source_schema")),
                   "source_table": _s(t.get("source_table")),
                   "table_id": _s(t.get("table_id")),
                   "role": primary_role(t),
                   "grain_keys": ke_analytics._json(t.get("grain_keys"), [])}
                  for t in _fact_table_rows(_s(row.get("fact_id")))]
    if not tables:
        tables = [t for t in _sql_tables(source_sql) if t.get("from")][:1]
    action = "reuse" if row else "create"
    if row:
        fid = _s(row.get("fact_id"))
        code = _s(row.get("code")) or _fact_code(_s((tables or [{}])[0].get("source_table")))
        name = _s(row.get("name")) or fact_name
        use_grain = _s(row.get("grain")) or grain or _declared_grain(source_sql) or "row"
    else:
        if not tables:
            return {"ok": False, "error": "fact_table_required",
                    "hint": ("没有 fact_id/fact_table，且 SQL 里没有可识别的 FROM 表；"
                             "请显式传 fact_table 或 fact_id")}
        defaults = _fact_defaults(tables[0], fact_name, grain, source_sql)
        fid = fid or defaults["fact_id"]
        code, name = defaults["code"], defaults["name"]
        use_grain = defaults["grain"]
        if _load_fact(fid):
            action = "reuse"
            row = _load_fact(fid)
            code = _s(row.get("code")) or code
            name = _s(row.get("name")) or name
            use_grain = _s(row.get("grain")) or use_grain
    if action == "create" and apply:
        ke_db.psql(
            "INSERT INTO analytics.fact (fact_id, code, name, description, grain, status) "
            "VALUES (%s, %s, %s, '', %s, 'active') "
            "ON CONFLICT (fact_id) DO UPDATE SET status='active', updated_at=now();"
            % (_q(fid), _q(code), _q(name), _q(use_grain)), stdin=True)
    elif row and _s(row.get("status")) != "active" and apply:
        ke_db.psql("UPDATE analytics.fact SET status='active', updated_at=now() "
                   " WHERE fact_id=%s;" % _q(fid), stdin=True)
    return {"ok": True, "fact_id": fid, "code": code, "name": name,
            "grain": use_grain, "action": action, "fact_tables": tables,
            "warnings": warnings}


def _fact_table_rows(fact_id: str) -> list[dict]:
    return ke_db.psql_csv(
        "SELECT * FROM analytics.fact_table WHERE fact_id=%s ORDER BY sort_order, table_id"
        % _q(fact_id))


def _demote_other_primary(fact_id: str, keep_table_id: str, columns: dict) -> None:
    """显式 primary 时先把同事实的其它 primary 降为 secondary（兼容两套列）。"""
    where = ("fact_id=%s AND table_id<>%s" % (_q(fact_id), _q(keep_table_id)))
    sets = []
    if columns.get("role"):
        sets.append("role='secondary'")
    if columns.get("is_primary"):
        sets.append("is_primary=false")
    if not sets:
        return
    ke_db.psql("UPDATE analytics.fact_table SET %s WHERE %s;"
               % (", ".join(sets), where), stdin=True)


def ensure_fact_table(fact_id: str, tables: list[dict], grain: str = "",
                      apply: bool = False) -> dict:
    """补齐事实表；未指定 role 时：首个表 primary，其余 secondary。"""
    fid = _s(fact_id).strip()
    tables = parse_fact_table(tables)
    if not fid or not tables:
        return {"ok": False, "error": "fact_table_required",
                "hint": "need fact_id + fact_table"}
    existing = _fact_table_rows(fid)
    existing_keys = {(_s(t.get("source_schema")), _s(t.get("source_table"))): t
                     for t in existing}
    used_ids = {_s(t.get("table_id")) for t in existing}
    has_primary = bool(primary_tables(existing))
    columns = fact_table_columns()
    out_rows, actions, warnings = [], [], []
    for index, table in enumerate(tables):
        key = (_s(table.get("source_schema")), _s(table.get("source_table")))
        current = existing_keys.get(key) or {}
        table_id = _s(table.get("table_id") or current.get("table_id"))
        if not table_id:
            table_id = _ident(key[1], "table")
            if table_id in used_ids and table_id not in {
                    _s(t.get("table_id")) for t in existing if
                    (_s(t.get("source_schema")), _s(t.get("source_table"))) == key}:
                table_id = "%s_%s" % (table_id, len(used_ids) + 1)
        role = _s(table.get("role")).strip().lower()
        if role not in FACT_ROLES:
            role = primary_role(current) if current else (
                FACT_ROLE_PRIMARY if not has_primary else FACT_ROLE_SECONDARY)
        grain_keys = list(table.get("grain_keys") or [])
        if not grain_keys and _s(grain).strip():
            grain_keys = _grain_keys(grain)
        row = {"fact_id": fid, "table_id": table_id,
               "source_schema": key[0], "source_table": key[1],
               "role": role, "grain_keys": grain_keys,
               "sort_order": int(current.get("sort_order")
                                 or (10 + index * 10)), "status": "active"}
        if role == FACT_ROLE_PRIMARY:
            has_primary = True
        if apply:
            if role == FACT_ROLE_PRIMARY:
                _demote_other_primary(fid, table_id, columns)
            ke_db.psql(_fact_table_upsert_sql(row, columns), stdin=True)
        actions.append({"kind": "fact_table", "table_id": table_id,
                        "action": "update" if current else "create",
                        "role": role, "source_schema": key[0], "source_table": key[1]})
        out_rows.append(row)
        used_ids.add(table_id)
    return {"ok": True, "fact_id": fid, "fact_tables": out_rows,
            "actions": actions, "warnings": warnings,
            "role_columns": columns}


def ensure_binding(fact_id: str, service_id: str, apply: bool = False) -> dict:
    rid = _s(fact_id).strip()
    sid = _s(service_id).strip()
    if not rid or not sid:
        return {"ok": False, "error": "binding_required",
                "hint": "binding 需要 fact_id + service_id"}
    row = _row(
        "SELECT binding_id, binding_type, status FROM analytics.binding "
        " WHERE object_type='fact' AND object_id=%s AND service_id=%s AND status='active' "
        " ORDER BY binding_id LIMIT 1" % (_q(rid), _q(sid)))
    if row:
        return {"ok": True, "binding_id": _s(row.get("binding_id")), "action": "reuse"}
    binding_id = "bind_%s" % rid
    if _row("SELECT binding_id FROM analytics.binding WHERE binding_id=%s LIMIT 1"
            % _q(binding_id)):
        binding_id = "bind_%s_%s" % (rid, _ident(sid, "service"))
    if apply:
        ke_db.psql(
            "INSERT INTO analytics.binding "
            "(binding_id, object_type, object_id, service_id, binding_type, tool_name, status) "
            "VALUES (%s, 'fact', %s, %s, 'self_service', '', 'active') "
            "ON CONFLICT (binding_id) DO UPDATE SET status='active', service_id=EXCLUDED.service_id;"
            % (_q(binding_id), _q(rid), _q(sid)), stdin=True)
    return {"ok": True, "binding_id": binding_id, "action": "create"}


def ensure_scenario_fact(scenario_id: str, fact_id: str, apply: bool = False,
                         note: str = "") -> dict:
    sid, fid = _s(scenario_id).strip(), _s(fact_id).strip()
    if not sid or not fid:
        return {"ok": False, "error": "scenario_fact_required"}
    if apply:
        ke_db.psql(
            "INSERT INTO analytics.scenario_fact (scenario_id, fact_id, sort_order, note, status) "
            "VALUES (%s, %s, 10, %s, 'active') "
            "ON CONFLICT (scenario_id, fact_id) DO UPDATE "
            "SET status='active', note=EXCLUDED.note;"
            % (_q(sid), _q(fid), _q(note)), stdin=True)
    return {"ok": True, "scenario_id": sid, "fact_id": fid, "status": "active"}


def upsert_scenario(scenario_id: str, name: str, description: str = "",
                    service_id: str = "", source_locator: str = "",
                    source_sql: str = "", apply: bool = False) -> dict:
    """写 scenario 配置行；`service_id` 为空时写 NULL（不要求外部/平台服务）。"""
    sid = _s(scenario_id).strip()
    if not sid or not _s(name).strip():
        return {"ok": False, "error": "scenario_required", "hint": "scenario_id/name 必填"}
    old = _row("SELECT scenario_id, source_sql, sql_semantics FROM analytics.scenario "
               " WHERE scenario_id=%s LIMIT 1" % _q(sid))
    action = "update" if old else "create"
    warnings: list[str] = []
    if old and _s(old.get("source_sql")) and \
            sql_fingerprint(old.get("source_sql")) != sql_fingerprint(source_sql):
        warnings.append("source_sql_changed: sql_semantics 未自动清空，需重新 plan/apply 校验")
    service_value = _q(service_id) if _s(service_id).strip() else "NULL"
    if apply:
        ke_db.psql(
            "INSERT INTO analytics.scenario "
            "(scenario_id, name, description, service_id, source_locator, source_sql, status) "
            "VALUES (%s, %s, %s, %s, %s, %s, 'active') "
            "ON CONFLICT (scenario_id) DO UPDATE SET name=EXCLUDED.name, "
            "description=EXCLUDED.description, "
            "service_id=COALESCE(EXCLUDED.service_id, analytics.scenario.service_id), "
            "source_locator=EXCLUDED.source_locator, source_sql=EXCLUDED.source_sql, "
            "status='active', updated_at=now();"
            % (_q(sid), _q(name), _q(description), service_value,
               _q(source_locator), _q(source_sql)), stdin=True)
    return {"ok": True, "scenario_id": sid, "action": action, "warnings": warnings}


# ---------------------------------------------------------------------------
# canonical 页面 + 旧页清理交接
# ---------------------------------------------------------------------------
def _page_attributes(row: dict) -> dict:
    raw = row.get("page_metadata") or row.get("md") or "{}"
    try:
        meta = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    except Exception:  # noqa: BLE001
        return {}
    ont = meta.get("ontology") if isinstance(meta, dict) else {}
    attrs = (ont or {}).get("attributes") if isinstance(ont, dict) else None
    return attrs if isinstance(attrs, dict) else (meta.get("attributes") or {})


def legacy_slugs_from_pages(rows: list[dict], scenario_id: str, name: str = "",
                            source_sql: str = "", source_locator: str = "") -> list[str]:
    """纯函数：从活页行里挑旧 slug（source_locator / 同标题 / 同 SQL 指纹）。"""
    canonical = canonical_slug(scenario_id)
    live = {_s(r.get("slug")): r for r in (rows or []) if r.get("slug")}
    out: list[str] = []
    loc = _s(source_locator).strip()
    if loc.startswith("page:"):
        loc_slug = loc[5:].strip()
        if loc_slug and loc_slug != canonical and loc_slug in live:
            out.append(loc_slug)
    title = "%s%s" % (SCENARIO_TITLE_PREFIX, _s(name))
    fingerprint = sql_fingerprint(source_sql)
    for slug, row in live.items():
        if slug == canonical:
            continue
        if title and _s(row.get("title")) == title:
            out.append(slug)
            continue
        attrs = _page_attributes(row)
        if _s(attrs.get("analytics:sqlStatement")) and \
                sql_fingerprint(attrs.get("analytics:sqlStatement")) == fingerprint:
            out.append(slug)
    return sorted(set(out))


def legacy_slug_candidates(kb_id: str, scenario_id: str, name: str = "",
                           source_sql: str = "", source_locator: str = "") -> list[str]:
    """找出指向同一场景的**旧活页**（只回报，不删除）。

    判定只用：① `source_locator=page:<slug>`；② 同标题 + 同 page_type；
    ③ 页面 `analytics:sqlStatement` 指纹相同。**不用页面相似度**。
    """
    try:
        rows = ke_db.psql_csv(
            "SELECT slug, title, COALESCE(page_metadata::text,'{}') AS page_metadata "
            "  FROM wiki_pages WHERE knowledge_base_id=%s AND deleted_at IS NULL "
            "   AND page_type=%s" % (_q(kb_id), _q(SCENARIO_PAGE_TYPE)))
    except Exception:  # noqa: BLE001  清理候选失败不阻断保存
        return []
    return legacy_slugs_from_pages(rows, scenario_id, name, source_sql, source_locator)



def _cleanup_payload(kb_id: str, legacy_slugs: list[str]) -> dict:
    """清理交接：只给 `audit_purge(slugs=...)` 的参数，不新增清理工具。"""
    slugs = sorted(set(str(x) for x in (legacy_slugs or []) if str(x).strip()))
    return {
        "legacy_slugs": slugs,
        "handoff": {
            "tool": "audit_purge",
            "dry_run": {"kb_id": kb_id, "slugs": slugs, "dry_run": True},
            "apply": {"kb_id": kb_id, "slugs": slugs, "dry_run": False},
            "note": ("先 audit_purge(slugs=..., dry_run=true) 念 will_delete/not_found 清单，"
                     "用户确认后再 dry_run=false 硬删；本工具不删除页面。"),
        },
    }


def _verification_lines(receipt: dict, decision: str) -> list[str]:
    """场景页“校验”段落：本地语法 + 执行状态（本工具不执行 SQL）。"""
    receipt = receipt or {}
    syntax_ok = receipt.get("sql_syntax_ok")
    if syntax_ok is None:
        syntax_ok = receipt.get("ok")
    sql_hash = _s(receipt.get("sql_hash"))
    executed = bool(receipt.get("sql_executed"))
    requires = receipt.get("requires_run_select")
    if requires is None:
        requires = not executed
    lines = [
        "- SQL 语法（本地静态）：%s%s"
        % ("通过" if syntax_ok else "失败",
           "（sql_hash=`%s`）" % sql_hash[:16] if sql_hash else ""),
        "- SQL 执行：%s（scenario_save 不调用外部查询工具；executed=%s，requires_run_select=%s）"
        % ("agent 已执行" if executed else "未执行", executed, requires),
        "- 场景决策：`%s`" % _s(decision),
    ]
    execution = receipt.get("sql_execution") or {}
    if execution:
        lines.append("- 执行回执（仅审计）：tool=`%s` service=`%s` row_count=%s hash_match=%s"
                     % (_s(execution.get("tool")), _s(execution.get("service_name")),
                        _s(execution.get("row_count")), _s(execution.get("hash_match"))))
    if receipt.get("errors"):
        lines.append("- 语法错误：`%s`" % "`, `".join(_s(x) for x in receipt["errors"]))
    if receipt.get("error") and not syntax_ok:
        lines.append("- 校验错误：`%s`" % _s(receipt.get("error")))
    return lines


def _scenario_page_from_spec(kb_id: str, spec: dict, verification: dict | None = None,
                             decision: str = "", cleanup: dict | None = None) -> dict:
    page = ke_analytics._page_of("scenario", spec)
    extras = []
    if verification is not None:
        extras.append({"title": "场景校验",
                       "lines": _verification_lines(verification, decision)})
    if cleanup and cleanup.get("legacy_slugs"):
        hand = (cleanup.get("handoff") or {}).get("dry_run") or {}
        extras.append({"title": "清理交接", "lines": [
            "- 旧页 slug：`%s`" % "`, `".join(cleanup["legacy_slugs"]),
            "- 交接：`audit_purge(%s)`（先 dry_run 念清单，再硬删）"
            % ", ".join("%s=%r" % (k, v) for k, v in hand.items()),
        ]})
    page["extra_sections"] = extras
    body = page_body(kb_id, page)
    if _s(spec.get("source_sql")) and _s(spec.get("source_sql")) not in body:
        # 兜底：属性渲染不可用时，SQL 仍必须出现在正文
        page["extra_sections"].append(
            {"title": "SQL", "body": "```sql\n%s\n```" % _s(spec.get("source_sql"))})
        body = page_body(kb_id, page)
    page["_sql_in_body"] = bool(_s(spec.get("source_sql")) and
                                _s(spec.get("source_sql")) in body)
    page["_scenario"] = {"scenario_id": _s(spec.get("scenario_id")),
                         "name": _s(spec.get("name")),
                         "source_sql": _s(spec.get("source_sql"))}
    return page


def scenario_page(kb_id: str, scenario_id: str, verification: dict | None = None,
                  decision: str = "", cleanup: dict | None = None) -> dict:
    """canonical 场景页（entity）：SQL 走数据属性，校验/清理交接走 extra_sections。"""
    return _scenario_page_from_spec(
        kb_id, ke_analytics.scenario_spec(scenario_id), verification, decision, cleanup)



def page_body(kb_id: str, page: dict) -> str:
    """按内核 entity 渲染规则取正文（只读；用于“SQL 是否在正文”自检）。"""
    try:
        import ke_pages  # noqa: PLC0415
        return ke_pages.render_entity_content(kb_id, page)
    except Exception:  # noqa: BLE001
        return ""


def _page_infos(kb_id: str, scenario_id: str, name: str, source_sql: str,
                description: str, sql_semantics: dict | None, fact_id: str,
                fact_code: str, service_name: str, verification: dict,
                decision: str, cleanup: dict) -> tuple[dict, dict]:
    spec = {"scenario_id": scenario_id, "name": name,
            "description": description, "source_sql": source_sql,
            "sql_semantics": sql_semantics or {}}
    page = _scenario_page_from_spec(kb_id, spec, verification, decision, cleanup)
    pages = {
        "scenario": {"slug": page["slug"], "title": page["title"],
                     "page_type": page.get("page_type"), "mode": page.get("mode"),
                     "sql_in_body": page.get("_sql_in_body", False)},
        "fact": {}, "service": {},
    }
    if fact_id:
        try:
            fact_page = ke_analytics._page_of("fact", ke_analytics.fact_spec(fact_id))
            pages["fact"] = {"slug": fact_page["slug"], "title": fact_page["title"],
                             "page_type": fact_page.get("page_type")}
        except Exception:  # noqa: BLE001  事实页预览失败不回滚保存
            pages["fact"] = {"slug": "analytics/fact/%s" % _s(fact_code),
                             "title": "事实：%s" % _s(fact_code)}
    if service_name:
        pages["service"] = {"slug": ke_analytics._service_slug(service_name),
                            "title": "MCP 服务：%s" % service_name,
                            "page_type": "agent:MCPService"}
    return page, pages


def _apply_canonical_pages(kb_id: str, page: dict, fact_id: str,
                           service_id: str, scenario_id: str = "") -> dict:
    """先同步场景/事实/服务页与语义边，再写带 extra_sections 的 canonical 场景页。

    场景页必须先存在，`sync_pages_affected` 重建边时才能解析
    `scenarioBasedOnFact` / `scenarioUsesMcpService` 的目标节点；否则会报 missing_page。
    `service_id` 为空（保存时未给服务）只同步场景/事实页，不造服务边。
    """
    base = {}
    targets = {"scenario": [scenario_id], "fact": [fact_id]}
    if _s(service_id).strip():
        targets["service"] = [service_id]
    try:
        base = ke_analytics.sync_pages_affected(
            kb_id, targets, dry_run=False, sync_folders=True)
    except Exception as exc:  # noqa: BLE001  单类页失败不阻断场景页
        base = {"ok": False, "error": str(exc)[:400]}
    import ke_pages  # noqa: PLC0415
    receipt = ke_pages.write_knowledge(
        kb_id, page, strict_source=True, sync_folders=False)
    try:
        ke_pages.sync_folders(kb_id)
    except Exception as exc:  # noqa: BLE001
        receipt.setdefault("warnings", []).append("sync_folders: %s" % str(exc)[:200])
    return {"base": base, "page": receipt,
            "ok": bool(receipt.get("applied") or receipt.get("ok"))}


def _write_enabled() -> bool:
    return _s(os.environ.get("BODHI_ANALYTICS_WRITE", "1")).strip().lower() \
        not in ("0", "false", "off", "no")


def _new_scenario_id(name: str, intent: str, service_id: str) -> str:
    seed = "|".join([_s(name).strip().lower(), _s(intent).strip().lower(),
                     _s(service_id).strip()])
    return "sc_%s" % hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]


def scenario_save(kb_id: str = "", name: str = "", intent: str = "",
                  source_sql: str = "", service_name: str = "", service_id: str = "",
                  fact_table: Any = None, fact_id: str = "", grain: str = "",
                  fact_name: str = "", scenario_id: str = "", description: str = "",
                  dry_run: Any = True, confirm: Any = False, max_rows: int = 20,
                  session_no: str = "", timeout: float = 30.0,
                  sql_execution: Any = None) -> dict:
    """保存标准取数场景（最小契约）：本地语法/配置校验 → 决策 → 写配置 → 同步 canonical 页。

    **本工具不执行 SQL**：只做 SQL 语法（单条只读 SELECT/WITH、禁 DML/DDL、括号/字面量
    闭合）与本地配置（fact / fact_table / binding / scenario_fact）校验；SQL 是否可执行
    由 agent 用场景绑定 MCP 的只读查询工具实际执行。返回 `sql_syntax_ok` /
    `sql_executed` / `requires_run_select` / `sql_hash`；可选 `sql_execution` 是 agent 的
    执行回执，**只用于审计与 `sql_hash` 匹配**（hash 不一致按未执行处理），不回放、不重试。

    入参：`kb_id`、`name`、`source_sql` 必填；`service_name|service_id` **可选**
    （不传则跳过 binding/服务页并给 warning；显式传了但本地配置查不到仍 fail closed）；
    可选 `fact_table` / `fact_id` / `grain` / `fact_name` / `scenario_id` / `description`；
    `dry_run` 默认 **true**（只校验 + 预览），写库必须 `dry_run=false` + `confirm=true`。
    `max_rows` / `timeout` 仅为旧调用兼容保留，本工具已不执行 SQL。
    """
    raw_kb = _s(kb_id).strip()
    name, sql = _s(name).strip(), _s(source_sql).strip()
    apply = not _as_bool(dry_run, True)
    confirmed = _as_bool(confirm, False)
    syntax = validate_sql_syntax(sql)
    sql_hash = _s(syntax.get("sql_hash"))
    execution, sql_executed, requires_run_select, exec_warnings = _sql_execution_state(
        sql_execution, sql_hash)
    sql_receipt = {"sql_hash": sql_hash,
                   "sql_syntax_ok": bool(syntax.get("ok")),
                   "sql_executed": sql_executed,
                   "requires_run_select": requires_run_select,
                   "sql_execution": execution,
                   "syntax": syntax}
    if not raw_kb or not name or not sql:
        return dict({"ok": False, "error": "invalid_argument", "decision": "blocked",
                     "hint": "kb_id / name / source_sql 必填"}, **sql_receipt)
    if not syntax.get("ok"):
        return dict({"ok": False, "error": "sql_syntax_error", "decision": "blocked",
                     "errors": syntax.get("errors") or [],
                     "hint": ("本地语法校验失败（本工具不执行 SQL）：先修正 SQL 再保存；"
                              "可执行性仍由 agent 用场景绑定服务的只读查询工具确认")},
                    **sql_receipt)
    if apply and not _write_enabled():
        return dict({"ok": False, "error": "analytics_write_disabled",
                     "decision": "blocked",
                     "hint": "设置 BODHI_ANALYTICS_WRITE=1 后才允许写 analytics 配置"},
                    **sql_receipt)
    try:
        kb, kb_name, _note = ke_db.resolve_kb_id(raw_kb)
    except Exception as exc:  # noqa: BLE001
        return dict({"ok": False, "error": "kb_not_found", "kb_id": raw_kb,
                     "decision": "blocked", "detail": str(exc)[:300]}, **sql_receipt)
    resolved = resolve_service(service_name, service_id,
                               allow_missing=True, with_platform=False)
    if not resolved.get("ok"):
        return dict(resolved, kb_id=kb, kb_name=kb_name, decision="blocked", **sql_receipt)
    service = dict(resolved.get("service") or {})
    svc_id = _s(service.get("service_id"))
    svc_name = _s(service.get("service_name"))
    verification = dict(syntax)
    verification.update({"sql_execution": execution, "sql_executed": sql_executed,
                         "requires_run_select": requires_run_select,
                         "service_name": svc_name, "service_id": svc_id})

    comparison = compare_scenarios(
        _active_scenarios(), name=name, intent=_s(intent), source_sql=sql,
        service_id=svc_id, scenario_id=_s(scenario_id))
    decision = _s(comparison.get("decision"))
    target = comparison.get("target") or {}
    if decision == "update":
        sid = _s(comparison.get("scenario_id"))
    elif decision == "create":
        sid = _s(comparison.get("scenario_id")) or _new_scenario_id(name, intent, svc_id)
    else:
        sid = _s(scenario_id) or _s((comparison.get("candidates") or [{}])[0]
                                    .get("scenario_id")) or _new_scenario_id(name, intent, svc_id)
    desc = _s(description).strip() or _s(intent).strip()
    locator = "page:%s" % canonical_slug(sid)
    fact = _ensure_fact(fact_id=fact_id, fact_name=fact_name, fact_table=fact_table,
                        grain=grain, source_sql=sql, apply=False)
    if not fact.get("ok"):
        return dict(fact, kb_id=kb, kb_name=kb_name, decision=decision,
                    verification=verification,
                    candidates=comparison.get("candidates") or [], **sql_receipt)
    tables = ensure_fact_table(_s(fact.get("fact_id")), fact.get("fact_tables") or [],
                               grain=_s(fact.get("grain")), apply=False)
    if not tables.get("ok"):
        return dict(tables, kb_id=kb, decision=decision,
                    verification=verification, **sql_receipt)
    if svc_id:
        binding = ensure_binding(_s(fact.get("fact_id")), svc_id, apply=False)
    else:
        binding = {"ok": True, "binding_id": "", "action": "skip",
                   "skipped": True, "error": "service_not_provided"}
    old_locator = _s(target.get("source_locator"))
    legacy = legacy_slug_candidates(kb, sid, name, sql, old_locator)
    cleanup = _cleanup_payload(kb, legacy)
    existing_spec = {}
    if target:
        try:
            existing_spec = ke_analytics.scenario_spec(sid)
        except Exception:  # noqa: BLE001
            existing_spec = {}
    page, pages = _page_infos(
        kb, sid, name, sql, desc, existing_spec.get("sql_semantics") or {},
        _s(fact.get("fact_id")), _s(fact.get("code")), svc_name,
        verification, decision, cleanup)
    actions = [{"kind": "fact", "id": _s(fact.get("fact_id")),
                "action": _s(fact.get("action"))}]
    actions += tables.get("actions") or []
    actions.append({"kind": "binding", "id": _s(binding.get("binding_id")),
                    "action": _s(binding.get("action"))})
    actions.append({"kind": "scenario", "id": sid,
                    "action": "create" if decision == "create" else "update"})
    actions.append({"kind": "scenario_fact", "id": sid,
                    "fact_id": _s(fact.get("fact_id"))})
    warnings = (list(syntax.get("warnings") or [])
                + list(resolved.get("warnings") or [])
                + list(exec_warnings)
                + list(fact.get("warnings") or [])
                + list(tables.get("warnings") or []))
    page_info = dict(pages["scenario"])
    page_info["exists"] = bool(target)
    result = {
        "ok": True, "kb_id": kb, "kb_name": kb_name,
        "dry_run": not apply, "applied": False, "decision": decision,
        # 顶层 scenario_id：create/update 都回（dry_run 预览同样回），
        # 与 `page.slug` 的 `analytics/scenario/<scenario_id>` 尾段同值。
        "scenario_id": sid,
        "reason": _s(comparison.get("reason")),
        "scenario": {"scenario_id": sid, "name": name, "description": desc,
                     "service_id": svc_id, "source_locator": locator,
                     "canonical_slug": canonical_slug(sid)},
        "service": {k: service.get(k) for k in
                    ("service_id", "service_name", "database_type")},
        # SQL 回执：本工具只做语法/本地配置校验，执行交给 agent。
        "sql_hash": sql_hash,
        "sql_syntax_ok": bool(syntax.get("ok")),
        "sql_executed": sql_executed,
        "requires_run_select": requires_run_select,
        "sql_execution": execution,
        "verification": verification,
        "fact": {"fact_id": _s(fact.get("fact_id")), "code": _s(fact.get("code")),
                 "name": _s(fact.get("name")), "grain": _s(fact.get("grain")),
                 "action": _s(fact.get("action")),
                 "fact_tables": tables.get("fact_tables") or []},
        "binding": binding, "pages": pages, "page": page_info,
        "actions": actions, "warnings": warnings, "cleanup": cleanup,
        "candidates": comparison.get("candidates") or [],
        "requires_user_confirmation": bool(comparison.get("requires_user_confirmation")),
    }

    if decision == "ambiguous":
        return dict(result, ok=False, status="needs_confirmation",
                    error="scenario_ambiguous",
                    hint="存在多个相似场景：请传 scenario_id 指定目标，或改名/补充 intent 后重试")
    if apply and not confirmed:
        return dict(result, ok=False, status="needs_confirmation",
                    error="confirm_required",
                    hint="写库需要 confirm=true；先核对 actions/page，再同一载荷重试")
    if not apply:
        return dict(result, hint=("未写库（dry_run）：核对 decision/sql_syntax_ok/page 后"
                                  "用 dry_run=false, confirm=true 重试"))
    # ---- apply ----
    fact_apply = _ensure_fact(fact_id=_s(fact.get("fact_id")), fact_name=fact_name,
                              fact_table=fact_table, grain=grain,
                              source_sql=sql, apply=True)
    if not fact_apply.get("ok"):
        return dict(result, ok=False, error=_s(fact_apply.get("error") or "fact_write_failed"))
    tables_apply = ensure_fact_table(_s(fact_apply.get("fact_id")),
                                     fact_apply.get("fact_tables") or [],
                                     grain=_s(fact_apply.get("grain")), apply=True)
    binding_apply = (ensure_binding(_s(fact_apply.get("fact_id")), svc_id, apply=True)
                     if svc_id else dict(binding, action="skip"))
    scen_apply = upsert_scenario(sid, name, desc, svc_id, locator, sql, apply=True)
    sf_apply = ensure_scenario_fact(sid, _s(fact_apply.get("fact_id")), apply=True,
                                    note="scenario_save")
    final_page = scenario_page(kb, sid, verification, decision, cleanup)
    written = _apply_canonical_pages(kb, final_page, _s(fact_apply.get("fact_id")),
                                      svc_id, sid)
    page_info = dict(pages["scenario"], exists=True, written=written.get("ok"))
    out = dict(result, applied=True, dry_run=False, page=page_info,
               pages=dict(pages, scenario=page_info),
               writes={"fact": fact_apply, "fact_tables": tables_apply,
                       "binding": binding_apply, "scenario": scen_apply,
                       "scenario_fact": sf_apply},
               page_write=written,
               warnings=warnings + list(scen_apply.get("warnings") or []))
    if not written.get("ok"):
        return dict(out, ok=False, error="page_write_failed",
                    hint="配置已写入，但 canonical 场景页写入失败；修复后原载荷重试（幂等）")
    return out

