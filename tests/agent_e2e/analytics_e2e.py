"""空 analytics KB · 独立 E2E 工具集（task_0004）。

职责
----
* 读取 `cases/analytics_e2e/*.json` 夹具（6 场景 + 早晚两个维度）；
* **只读**快照 analytics 配置表与知识页，生成与 v1.5 形状无关的语义快照；
* 与 `golden/analytics_semantics_baseline.json`（修复后的 bodhi KB）做
  **expected / regression** 分类比对；
* 提供 live 用例需要的隔离守卫、MCP 调用（真实系统执行）与 admin API 调用；
* 提供 e2e_ 前缀清理（teardown 只删 e2e_ 行，绝不碰生产）。

铁律
----
1. **生产库只读**：任何写操作前必须通过 `require_isolated_db()`；生产库名
   （默认 `WeKnora`）会被直接拒绝。
2. **不替代系统执行**：写语义层走 MCP
   `scenario_save` / `scenario_semantic_validate|plan|apply`；建维度走
   analytics-admin HTTP `/api/row`（真实管理入口）。SQL 只用于只读快照与
   e2e_ 前缀 teardown。
3. **ID 纪律**：本 E2E 创建的对象 ID 一律 `e2e_` 前缀；生产 ID 不允许出现在
   写语句里（`purge_e2e()` 生成语句时逐条断言）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
for _path in (str(HERE), str(REPO / "tests"), str(REPO / "tools" / "ke-core")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

CASES = HERE / "cases" / "analytics_e2e"
GOLDEN = HERE / "golden"
BASELINE = GOLDEN / "analytics_semantics_baseline.json"
SHAPE = "analytics-semantics/1.0"

E2E_PREFIX = "e2e_"
PRODUCTION_DB = "WeKnora"
ISOLATED_DB_PATTERN = r"(?i)(e2e|_test|test_|staging)"

# v1.5 已删除的列：任何快照/基线里都不允许出现（schema-engineer task_0001）。
LEGACY_KEYS = (
    "is_primary",
    "table_role",
    "metadata_hash",
    "physical_label",
    "format",
    "dependencies",
)
# `note` 只删了 field_mapping.note；scenario_fact.note 仍在，不能全局禁。
LEGACY_KEYS_SCOPED = {"field_mapping": ("note",)}

FACT_ROLES = ("primary", "secondary", "detail")

# 配置表（清理/空库断言用；顺序 = 先子后父）。
TABLES = (
    "enum_mapping",
    "field_mapping",
    "binding",
    "fact_dimension",
    "scenario_fact",
    "scenario_join",
    "scenario_filter",
    "base_metric",
    "derived_metric",
    "fact_field",
    "fact_table",
    "scenario",
    "fact",
    "dimension_table",
    "dimension_level",
    "dimension_attribute",
    "dimension",
)

PRIMARY_KEYS = {
    "fact": ["fact_id"],
    "fact_table": ["fact_id", "table_id"],
    "base_metric": ["metric_id"],
    "derived_metric": ["metric_id"],
    "fact_field": ["field_id"],
    "binding": ["binding_id"],
    "field_mapping": ["mapping_id"],
    "enum_mapping": ["enum_id"],
    "fact_dimension": ["fact_id", "dimension_id"],
    "scenario": ["scenario_id"],
    "scenario_join": ["scenario_id", "seq"],
    "scenario_filter": ["scenario_id", "seq"],
    "scenario_fact": ["scenario_id", "fact_id"],
    "dimension": ["dimension_id"],
    "dimension_level": ["dimension_id", "level_no"],
    "dimension_attribute": ["dimension_id", "attribute_code"],
    "dimension_table": ["dimension_id", "table_id"],
}

# e2e_ 前缀只挂在“归属对象”上（指标/映射的自动 ID 不带前缀）。
SCOPE_OWNER = {
    "fact": "fact_id", "fact_table": "fact_id", "base_metric": "fact_id",
    "derived_metric": "fact_id", "fact_field": "fact_id",
    "fact_dimension": "fact_id",
    "scenario": "scenario_id", "scenario_fact": "scenario_id",
    "scenario_join": "scenario_id", "scenario_filter": "scenario_id",
    "dimension": "dimension_id", "dimension_table": "dimension_id",
    "dimension_level": "dimension_id", "dimension_attribute": "dimension_id",
    "binding": "object_id",
}

STATUS_TABLES = ("fact", "fact_table", "base_metric", "derived_metric",
                 "fact_field", "binding", "field_mapping", "enum_mapping",
                 "fact_dimension", "scenario", "scenario_fact", "dimension",
                 "dimension_table")

JSON_COLUMNS = ("grain_keys", "formula_params", "sql_semantics")
BOOL_COLUMNS = ("is_enum", "required")
DROP_COLUMNS = {
    "fact_table": ("is_primary",),
    "base_metric": ("format",),
    "derived_metric": ("format", "dependencies"),
    "binding": ("metadata_hash",),
    "field_mapping": ("note",),
    "enum_mapping": ("physical_label",),
    "dimension_table": ("table_role",),
}


class E2EStateError(RuntimeError):
    """隔离/前置条件不满足：必须中止，不能“尽力执行”。"""


# ---------------------------------------------------------------------------
# 环境与夹具
# ---------------------------------------------------------------------------
def env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def live_enabled() -> bool:
    return env("BODHI_RUN_ANALYTICS_E2E") == "1"


def agent_live_enabled() -> bool:
    return live_enabled() and env("BODHI_RUN_ANALYTICS_AGENT_E2E") == "1"


def baseline_readonly_enabled() -> bool:
    return env("BODHI_ANALYTICS_E2E_BASELINE_DB") == "1"


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def manifest() -> dict:
    return load_json(CASES / "manifest.json")


def scenarios() -> list[dict]:
    return list(load_json(CASES / "scenarios.json").get("scenarios") or [])


def dimensions() -> dict:
    return load_json(CASES / "dimensions.json")


def baseline() -> dict:
    return load_json(BASELINE)


def strip_e2e(value) -> str:
    text = "" if value is None else str(value)
    return text[len(E2E_PREFIX):] if text.startswith(E2E_PREFIX) else text


def _db():
    import ke_db  # noqa: PLC0415

    return ke_db


def _q(value) -> str:
    return _db().sql_str(str(value))


def _rows(sql: str) -> list[dict]:
    return _db().psql_csv(sql)


def _psql(sql: str, stdin: bool = False) -> str:
    return _db().psql(sql, stdin=stdin)


def db_name() -> str:
    return env("BODHI_ANALYTICS_E2E_DB_NAME") or str(_db().DB_NAME)


def require_isolated_db() -> str:
    """写操作前的硬守卫：DB 名必须像 E2E 克隆，且不是生产库。"""
    name = db_name()
    if name.strip() == PRODUCTION_DB and not env("BODHI_ANALYTICS_E2E_DB_NAME"):
        raise E2EStateError(
            "拒绝写入生产库 %r：先 pg_dump/pg_restore 出 WeKnora_e2e，"
            "设置 BODHI_DB_NAME=WeKnora_e2e 后重跑" % name)
    if not re.search(ISOLATED_DB_PATTERN, name):
        raise E2EStateError(
            "BODHI_DB_NAME=%r 不像独立 E2E 克隆（需命中 %s）；"
            "生产库一律只读" % (name, ISOLATED_DB_PATTERN))
    return name


def kb_id(required: bool = True) -> str:
    value = env("BODHI_ANALYTICS_E2E_KB_ID")
    if not value and required:
        wanted = manifest()["kb"]["name"]
        rows = _rows("SELECT id, name FROM knowledge_bases WHERE deleted_at IS NULL "
                     "AND name=%s ORDER BY updated_at DESC LIMIT 1" % _q(wanted))
        value = str((rows[0] or {}).get("id") or "") if rows else ""
    if required and not value:
        raise E2EStateError(
            "E2E 知识库不存在：先按 runbook 建 %r，或设置 "
            "BODHI_ANALYTICS_E2E_KB_ID" % manifest()["kb"]["name"])
    return value


def source_kb_id(required: bool = True) -> str:
    """修复后 bodhi KB 的只读定位（基线生成/漂移检查用）。"""
    value = env("BODHI_ANALYTICS_BASELINE_KB_ID")
    if not value:
        rows = _rows("SELECT id FROM knowledge_bases WHERE deleted_at IS NULL "
                     "AND name=%s ORDER BY updated_at DESC LIMIT 1"
                     % _q(manifest()["kb"]["source_name"]))
        value = str((rows[0] or {}).get("id") or "") if rows else ""
    if required and not value:
        raise E2EStateError("找不到修复后 bodhi KB：%s"
                            % manifest()["kb"]["source_name"])
    return value


def require_e2e_kb() -> tuple[str, str]:
    """E2E KB 必须存在、名称像 E2E；返回 (id, name)。"""
    kid = kb_id()
    rows = _rows("SELECT id, name FROM knowledge_bases WHERE id=%s AND deleted_at IS NULL"
                 % _q(kid))
    if not rows:
        raise E2EStateError("E2E KB 不存在或已删除：%s" % kid)
    name = str(rows[0].get("name") or "")
    if not re.search(manifest()["kb"]["name_pattern"], name):
        raise E2EStateError(
            "BODHI_ANALYTICS_E2E_KB_ID 指向的库名 %r 不像 E2E 库"
            "（需命中 %s）；禁止写生产知识库"
            % (name, manifest()["kb"]["name_pattern"]))
    return kid, name


def mcp_url() -> str:
    """E2E 必须显式给独立 MCP 地址；绝不回退到生产 8765。"""
    url = env("BODHI_ANALYTICS_E2E_MCP_URL")
    if not url:
        raise E2EStateError(
            "必须设置 BODHI_ANALYTICS_E2E_MCP_URL（指向 isolated DB 的 bodhi-mcp）；"
            "默认 8765 生产实例一律不用")
    if urllib.parse.urlparse(url).netloc.endswith(":8765"):
        raise E2EStateError("E2E MCP 不允许使用生产端口 8765：%s" % url)
    return url


def admin_url() -> str:
    url = env("BODHI_ANALYTICS_E2E_ADMIN_URL")
    if not url:
        raise E2EStateError(
            "必须设置 BODHI_ANALYTICS_E2E_ADMIN_URL（指向 isolated DB 的 "
            "analytics-admin）；默认 8781 生产实例一律不用")
    return url.rstrip("/")


def mcp_client(timeout: int = 180):
    from mcp_client import MCP  # noqa: PLC0415

    return MCP(url=mcp_url(), timeout=timeout)


def admin_headers() -> dict:
    token = env("BODHI_ANALYTICS_ADMIN_TOKEN")
    return {"X-Admin-Token": token} if token else {}


def admin_call(path: str, body=None, timeout: float = 60.0) -> dict:
    """真实管理台 HTTP 入口（建维度/查 schema），不是 Python 侧写库替代。"""
    url = admin_url() + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url, data=data, method="POST" if data is not None else "GET",
        headers={"Content-Type": "application/json", "Accept": "application/json",
                 **admin_headers()})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        raise E2EStateError("analytics-admin %s HTTP %s: %s"
                            % (path, exc.code, detail)) from exc


def admin_upsert(table: str, values: dict) -> dict:
    out = admin_call("/api/row", {"table": table, "values": values})
    if not out.get("ok"):
        raise E2EStateError("admin upsert %s 失败：%s" % (table, out))
    return out.get("row") or {}


def admin_rows(table: str, limit: int = 1000) -> list[dict]:
    out = admin_call("/api/rows?table=%s&limit=%d"
                     % (urllib.parse.quote(table), limit))
    return list(out.get("rows") or [])


def admin_delete(table: str, values: dict) -> dict:
    return admin_call("/api/delete", {"table": table, "values": values})


def admin_sync(kb_id_value: str, kind: str = "all", ids=None,
               dry_run: bool = False) -> dict:
    body = {"kb_id": kb_id_value, "kind": kind, "dry_run": bool(dry_run)}
    if ids:
        body["ids"] = list(ids)
    return admin_call("/api/sync", body)


# ---------------------------------------------------------------------------
# 只读快照：v1.5 形状无关（兼容未迁移库的 is_primary 旧列）
# ---------------------------------------------------------------------------
def _norm_value(column: str, value):
    if value is None:
        return None
    if column in JSON_COLUMNS:
        if isinstance(value, (dict, list)):
            return value
        try:
            return json.loads(str(value) or "{}")
        except Exception:  # noqa: BLE001
            return str(value)
    if column in BOOL_COLUMNS:
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "t", "true", "yes")
    if isinstance(value, (int, float, bool, dict, list)):
        return value
    return str(value)


def _normalize_row(table: str, row: dict) -> dict:
    out = {}
    for key, value in (row or {}).items():
        if key in DROP_COLUMNS.get(table, ()) or key in LEGACY_KEYS_SCOPED.get(table, ()):
            continue
        out[key] = _norm_value(key, value)
    if table == "fact_table":
        role = str(out.get("role") or "").strip().lower()
        # 旧库只有 is_primary 时的兜底；新库 role 一定存在。
        if role not in FACT_ROLES:
            legacy = _norm_value("is_primary", (row or {}).get("is_primary"))
            role = "primary" if legacy is True else "secondary"
        out["role"] = role
    return out


def table_rows(table: str, active_only: bool = False) -> list[dict]:
    where = " WHERE status='active'" if active_only and table in STATUS_TABLES else ""
    rows = _rows("SELECT * FROM analytics.%s%s ORDER BY 1" % (table, where))
    return [_normalize_row(table, row) for row in rows]


def table_counts() -> dict:
    counts = {}
    for table in TABLES:
        rows = _rows("SELECT count(*) AS n FROM analytics.%s" % table)
        counts[table] = int((rows[0] or {}).get("n") or 0)
    return counts


def _first_column(table: str) -> str:
    return PRIMARY_KEYS[table][0]


def assert_empty_analytics(allow_services: tuple[str, ...] | None = None) -> dict:
    """空 analytics KB 断言：只有 E2E 服务登记行允许存在。"""
    require_isolated_db()
    allow = set(allow_services if allow_services is not None
                else (manifest()["services"]["service_name"],))
    counts = table_counts()
    bad = {t: n for t, n in counts.items() if n}
    if bad:
        detail = []
        for table in bad:
            ids = _rows("SELECT %s::text AS id FROM analytics.%s LIMIT 3"
                        % (_first_column(table), table))
            detail.append("%s=%d %s" % (table, bad[table],
                                        [r.get("id") for r in ids]))
        raise E2EStateError(
            "analytics KB 不是空库（用 e2e_ 前缀 + 隔离克隆重建）：%s"
            % "；".join(detail))
    services = _rows("SELECT service_id, service_name, status "
                     "FROM analytics.mcp_service ORDER BY 1")
    extra = [r for r in services if str(r.get("service_name")) not in allow]
    if extra:
        raise E2EStateError("空库只允许 E2E 服务登记行，实际还有：%s" % extra)
    if not [r for r in services if str(r.get("service_name")) in allow]:
        raise E2EStateError(
            "缺少 analytics.mcp_service 登记行：%s" % sorted(allow))
    return {"tables": counts, "services": services}


def assert_empty_pages(kb: str) -> dict:
    """E2E KB 只允许 runbook 预置的任务页；不允许任何 analytics 页。"""
    require_isolated_db()
    require_e2e_kb()
    rows = _rows(
        "SELECT slug, title FROM wiki_pages WHERE knowledge_base_id=%s "
        "AND deleted_at IS NULL AND (slug LIKE 'analytics/%%' "
        "OR slug LIKE 'agent/mcpservice/%%') ORDER BY slug" % _q(kb))
    if rows:
        raise E2EStateError(
            "E2E KB 里已有 analytics 页（应为空 KB）：%s"
            % [r.get("slug") for r in rows[:10]])
    return {"analytics_pages": 0}


def _sha(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def page_snapshot(kb: str) -> list[dict]:
    """页面只比语义属性/结构，不比正文全文与版本号。"""
    rows = _rows(
        "SELECT slug, title, page_type, "
        "COALESCE(page_metadata->'ontology'->'attributes', '{}'::jsonb)::text AS attrs "
        "FROM wiki_pages WHERE knowledge_base_id=%s AND deleted_at IS NULL "
        "AND (slug LIKE 'analytics/%%' OR slug LIKE 'agent/mcpservice/%%') "
        "ORDER BY slug" % _q(kb))
    out = []
    for row in rows:
        try:
            attrs = json.loads(row.get("attrs") or "{}")
        except Exception:  # noqa: BLE001
            attrs = {}
        semantics = str(attrs.get("analytics:sqlSemantics") or "")
        try:
            semantics_keys = sorted((json.loads(semantics) or {}).keys()) if semantics else []
        except Exception:  # noqa: BLE001
            semantics_keys = ["<invalid-json>"]
        sql = str(attrs.get("analytics:sqlStatement") or "")
        out.append({
            "slug": row.get("slug"),
            "title": row.get("title"),
            "page_type": row.get("page_type"),
            "has_sql": bool(sql.strip()),
            "sql_sha": _sha(sql),
            "has_note": bool(str(attrs.get("skos:note") or "").strip()),
            "semantics_keys": semantics_keys,
            "semantics_sha": _sha(semantics),
            "definition": str(attrs.get("skos:definition") or ""),
            "mapping_object_type": str(attrs.get("analytics:mappingObjectType") or ""),
        })
    return out


# ---------------------------------------------------------------------------
# 语义快照（code 为语义身份；ID 归一化后进快照）
# ---------------------------------------------------------------------------
def _index(rows: list[dict], key: str) -> dict:
    return {str(row.get(key)): row for row in rows}


def semantic_snapshot(kb: str = "", include_pages: bool = True) -> dict:
    """稳定语义快照；不含自动 ID/时间戳，ID 只以 *_norm 出现。"""
    facts = table_rows("fact", active_only=True)
    fact_tables = table_rows("fact_table", active_only=True)
    base_metrics = table_rows("base_metric", active_only=True)
    derived_metrics = table_rows("derived_metric", active_only=True)
    fields = table_rows("fact_field", active_only=True)
    bindings = table_rows("binding", active_only=True)
    mappings = table_rows("field_mapping", active_only=True)
    enums = table_rows("enum_mapping", active_only=True)
    fact_dims = table_rows("fact_dimension", active_only=True)
    scenarios = table_rows("scenario", active_only=True)
    scenario_facts = table_rows("scenario_fact", active_only=True)
    joins = table_rows("scenario_join")
    filters = table_rows("scenario_filter")
    dims = table_rows("dimension", active_only=True)
    dim_levels = table_rows("dimension_level")
    dim_attrs = table_rows("dimension_attribute")
    dim_tables = table_rows("dimension_table", active_only=True)
    services = _index(table_rows("mcp_service", active_only=True), "service_id")

    fact_code = {str(f.get("fact_id")): str(f.get("code")) for f in facts}
    dim_code = {str(d.get("dimension_id")): str(d.get("code")) for d in dims}
    metric_code = {str(m.get("metric_id")): str(m.get("code")) for m in base_metrics}
    metric_code.update({str(m.get("metric_id")): str(m.get("code"))
                        for m in derived_metrics})
    field_code = {str(f.get("field_id")): str(f.get("code")) for f in fields}

    mappings_by_binding: dict[str, list] = {}
    source_by_metric: dict[str, dict] = {}
    for row in mappings:
        item = {
            "kind": row.get("semantic_kind"),
            "code": (metric_code.get(str(row.get("semantic_id")))
                     or field_code.get(str(row.get("semantic_id")))
                     or dim_code.get(str(row.get("semantic_id")))
                     or str(row.get("semantic_id"))),
            "schema": row.get("source_schema"),
            "table": row.get("source_table"),
            "column": row.get("source_column"),
            "aggregation": row.get("aggregation"),
            "expression": row.get("expression"),
        }
        mappings_by_binding.setdefault(str(row.get("binding_id")), []).append(item)
        if row.get("semantic_kind") == "base_metric":
            source_by_metric[str(row.get("semantic_id"))] = row

    metrics = []
    for row in base_metrics:
        source = source_by_metric.get(str(row.get("metric_id"))) or {}
        metrics.append({
            "fact": fact_code.get(str(row.get("fact_id")), str(row.get("fact_id"))),
            "kind": "base", "code": row.get("code"), "name": row.get("name"),
            "data_type": row.get("data_type"), "unit": row.get("unit"),
            "aggregation": row.get("aggregation"),
            "additivity": row.get("additivity"),
            "filter": row.get("filter_expression"),
            "source_schema": source.get("source_schema"),
            "source_table": source.get("source_table"),
            "source_column": source.get("source_column"),
        })
    for row in derived_metrics:
        metrics.append({
            "fact": fact_code.get(str(row.get("fact_id")), str(row.get("fact_id"))),
            "kind": "derived", "code": row.get("code"), "name": row.get("name"),
            "unit": row.get("unit"), "expression": row.get("expression"),
        })

    field_enums: dict[str, dict] = {}
    for row in enums:
        if row.get("semantic_kind") != "non_metric_field":
            continue
        key = str(row.get("semantic_id"))
        field_enums.setdefault(key, {})[str(row.get("semantic_value"))] = \
            str(row.get("semantic_label") or "")

    field_rows = []
    for row in fields:
        source = next((m for m in mappings
                       if m.get("semantic_kind") == "non_metric_field"
                       and str(m.get("semantic_id")) == str(row.get("field_id"))), {})
        field_rows.append({
            "fact": fact_code.get(str(row.get("fact_id")), str(row.get("fact_id"))),
            "code": row.get("code"), "name": row.get("name"),
            "data_type": row.get("data_type"), "role": row.get("role"),
            "is_enum": row.get("is_enum"),
            "enums": field_enums.get(str(row.get("field_id")), {}),
            "source_schema": source.get("source_schema"),
            "source_table": source.get("source_table"),
            "source_column": source.get("source_column"),
        })

    dimension_rows = []
    for row in dims:
        did = str(row.get("dimension_id"))
        dimension_rows.append({
            "id_norm": strip_e2e(did),
            "code": row.get("code"), "name": row.get("name"),
            "member_key": row.get("member_key"),
            "levels": [{"level_no": lv.get("level_no"),
                        "level_name": lv.get("level_name"),
                        "attribute_code": lv.get("attribute_code"),
                        "formula_kind": lv.get("formula_kind"),
                        "formula_params": lv.get("formula_params"),
                        "data_type": lv.get("data_type")}
                       for lv in dim_levels if str(lv.get("dimension_id")) == did],
            "attributes": [{"attribute_code": a.get("attribute_code"),
                            "name": a.get("name"),
                            "data_type": a.get("data_type"),
                            "is_enum": a.get("is_enum")}
                           for a in dim_attrs if str(a.get("dimension_id")) == did],
            "tables": [{"schema": t.get("source_schema"),
                        "table": t.get("source_table")}
                       for t in dim_tables if str(t.get("dimension_id")) == did],
        })

    fact_rows = []
    for row in facts:
        fid = str(row.get("fact_id"))
        fact_rows.append({
            "id_norm": strip_e2e(fid), "code": row.get("code"),
            "name": row.get("name"), "grain": row.get("grain"),
            "tables": [{"schema": t.get("source_schema"),
                        "table": t.get("source_table"),
                        "role": t.get("role"),
                        "grain_keys": t.get("grain_keys") or []}
                       for t in fact_tables if str(t.get("fact_id")) == fid],
        })

    binding_rows = []
    for row in bindings:
        object_id = str(row.get("object_id"))
        service = services.get(str(row.get("service_id"))) or {}
        binding_rows.append({
            "object_type": row.get("object_type"),
            "object_id_norm": strip_e2e(object_id),
            "object_code": (fact_code.get(object_id) or dim_code.get(object_id)
                            or strip_e2e(object_id)),
            "service_name": service.get("service_name"),
            "binding_type": row.get("binding_type"),
            "mappings": sorted(mappings_by_binding.get(str(row.get("binding_id")), []),
                               key=lambda m: (str(m.get("kind")),
                                              str(m.get("code")),
                                              str(m.get("column")))),
        })


    scenario_rows = []
    for row in scenarios:
        sid = str(row.get("scenario_id"))
        service = services.get(str(row.get("service_id"))) or {}
        semantics = row.get("sql_semantics") or {}
        facts_for = [fact_code.get(str(sf.get("fact_id")), str(sf.get("fact_id")))
                     for sf in scenario_facts if str(sf.get("scenario_id")) == sid]
        scenario_rows.append({
            "id": sid, "id_norm": strip_e2e(sid),
            "name": row.get("name"), "description": row.get("description"),
            "service_name": service.get("service_name"),
            "sql_sha": _sha(str(row.get("source_sql") or "")),
            "facts": sorted(facts_for),
            "joins": [{"seq": j.get("seq"),
                       "left": [j.get("left_schema"), j.get("left_table"),
                                j.get("left_column")],
                       "right": [j.get("right_schema"), j.get("right_table"),
                                 j.get("right_column")],
                       "join_type": j.get("join_type")}
                      for j in joins if str(j.get("scenario_id")) == sid],
            "filters": [{"seq": f.get("seq"),
                         "table": f.get("table_name"),
                         "column": f.get("column_name"),
                         "expression": f.get("expression"),
                         "required": f.get("required")}
                        for f in filters if str(f.get("scenario_id")) == sid],
            "sql_semantics_keys": sorted(semantics.keys())
            if isinstance(semantics, dict) else [],
        })

    fact_dimension_rows = sorted(
        [{"fact": fact_code.get(str(fd.get("fact_id")), str(fd.get("fact_id"))),
          "dimension": dim_code.get(str(fd.get("dimension_id")),
                                    strip_e2e(fd.get("dimension_id"))),
          "fact_key": fd.get("fact_key"),
          "dimension_key": fd.get("dimension_key"),
          "join_type": fd.get("join_type")}
         for fd in fact_dims],
        key=lambda x: (str(x["fact"]), str(x["dimension"])))

    snapshot = {
        "shape": SHAPE,
        "facts": sorted(fact_rows, key=lambda x: str(x["id_norm"])),
        "metrics": sorted(metrics, key=lambda x: (str(x["fact"]), str(x["kind"]),
                                                  str(x["name"]),
                                                  str(x.get("source_column")))),
        "fields": sorted(field_rows, key=lambda x: (str(x["fact"]), str(x["name"]),
                                                    str(x.get("source_column")))),
        "dimensions": sorted(dimension_rows, key=lambda x: str(x["id_norm"])),
        "bindings": sorted(binding_rows, key=lambda x: (str(x["object_type"]),
                                                        str(x["object_code"]),
                                                        str(x["service_name"]))),
        "scenarios": sorted(scenario_rows, key=lambda x: str(x["id_norm"])),
        "fact_dimensions": fact_dimension_rows,
    }
    if include_pages and kb:
        snapshot["pages"] = page_snapshot(kb)
    return snapshot


def snapshot_sha(snapshot: dict) -> str:
    return _sha(json.dumps(snapshot, ensure_ascii=False, sort_keys=True))


def snapshot_e2e() -> dict:
    """e2e_ 前缀对象的原始快照（指标/映射按父对象归属；证据/对比用）。"""
    bindings = table_rows("binding")
    e2e_binding_ids = {str(r.get("binding_id")) for r in bindings
                       if str(r.get("object_id") or "").startswith(E2E_PREFIX)}
    out = {}
    for table in TABLES:
        rows = table_rows(table)
        if table in ("field_mapping", "enum_mapping"):
            scoped = [r for r in rows
                      if str(r.get("binding_id")) in e2e_binding_ids]
        else:
            owner = SCOPE_OWNER[table]
            scoped = [r for r in rows
                      if str(r.get(owner) or "").startswith(E2E_PREFIX)]
        if scoped:
            out[table] = scoped
    return out


# ---------------------------------------------------------------------------
# e2e_ 前缀清理（唯一允许的写 SQL；逐条断言前缀）
# ---------------------------------------------------------------------------
def _prefix(col: str) -> str:
    return "left(%s, %d) = %s" % (col, len(E2E_PREFIX), _q(E2E_PREFIX))


def purge_statements() -> list[str]:
    """生成 teardown 语句；只按 e2e_ 前缀删，生产 ID 不可能命中。"""
    bindings = ("SELECT binding_id FROM analytics.binding "
                "WHERE %s" % _prefix("object_id"))
    scoped = {
        "enum_mapping": "binding_id IN (%s)" % bindings,
        "field_mapping": "binding_id IN (%s)" % bindings,
        "binding": _prefix("object_id"),
        "fact_dimension": _prefix("fact_id"),
        "scenario_fact": _prefix("scenario_id"),
        "scenario_join": _prefix("scenario_id"),
        "scenario_filter": _prefix("scenario_id"),
        "base_metric": _prefix("fact_id"),
        "derived_metric": _prefix("fact_id"),
        "fact_field": _prefix("fact_id"),
        "fact_table": _prefix("fact_id"),
        "scenario": _prefix("scenario_id"),
        "fact": _prefix("fact_id"),
        "dimension_table": _prefix("dimension_id"),
        "dimension_level": _prefix("dimension_id"),
        "dimension_attribute": _prefix("dimension_id"),
        "dimension": _prefix("dimension_id"),
    }
    return ["DELETE FROM analytics.%s WHERE %s;" % (table, scoped[table])
            for table in TABLES]


def purge_e2e() -> dict:
    require_isolated_db()
    statements = purge_statements()
    for sql in statements:
        if E2E_PREFIX not in sql:
            raise E2EStateError("清理语句缺少 e2e_ 前缀守卫：%s" % sql)
    _psql("BEGIN;\n" + "\n".join(statements) + "\nCOMMIT;", stdin=True)
    return {"statements": len(statements), "counts": table_counts()}


def purge_e2e_pages(kb: str) -> dict:
    """删 E2E KB 内的 analytics 投影页与图节点（KB 名必须像 E2E）。"""
    require_isolated_db()
    require_e2e_kb()
    rows = _rows(
        "SELECT slug FROM wiki_pages WHERE knowledge_base_id=%s "
        "AND deleted_at IS NULL AND (slug LIKE 'analytics/%%' "
        "OR slug LIKE 'agent/mcpservice/%%') ORDER BY slug" % _q(kb))
    slugs = [str(r.get("slug")) for r in rows if r.get("slug")]
    deleted = {}
    if slugs:
        import ke_pages  # noqa: PLC0415

        deleted = ke_pages.delete_pages(kb, slugs, sync_folders=True)
    return {"slugs": slugs, "deleted": deleted}


def reset_e2e_state(kb: str) -> dict:
    """teardown：先删页，再删 e2e_ 配置行；返回清理后计数（应为空）。"""
    pages = purge_e2e_pages(kb)
    rows = purge_e2e()
    return {"pages": pages, "rows": rows, "counts": table_counts()}


# ---------------------------------------------------------------------------
# 基线比对：expected vs regression
# ---------------------------------------------------------------------------
def _canon(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _norm_filter(value) -> str:
    text = re.sub(r"\s+", "", str(value or "")).lower()
    return text.replace("'", "")


def _metric_key(row: dict) -> tuple:
    if row.get("kind") == "derived":
        return ("derived", str(row.get("name")),
                re.sub(r"\s+", "", str(row.get("expression") or "")))
    return (str(row.get("name")), str(row.get("aggregation") or ""),
            _norm_filter(row.get("filter")), str(row.get("source_column") or ""))


def _metrics_for(snapshot: dict, fact_code: str) -> list[dict]:
    return [m for m in snapshot.get("metrics") or []
            if str(m.get("fact")) == str(fact_code)]


def _fields_for(snapshot: dict, fact_code: str) -> list[dict]:
    return [f for f in snapshot.get("fields") or []
            if str(f.get("fact")) == str(fact_code)]


def _dimension_links(snapshot: dict, fact_code: str) -> list[dict]:
    return [d for d in snapshot.get("fact_dimensions") or []
            if str(d.get("fact")) == str(fact_code)]


def _find_metric(rows: list[dict], spec: dict) -> dict:
    if spec.get("kind") == "derived" or spec.get("expression"):
        target = ("derived", str(spec.get("name")),
                  re.sub(r"\s+", "", str(spec.get("expression") or "")))
        return next((r for r in rows if _metric_key(r) == target), {})
    name = str(spec.get("name"))
    aggregation = str(spec.get("aggregation") or "")
    filter_text = _norm_filter(spec.get("filter"))
    column = spec.get("source_column")
    cands = [r for r in rows
             if str(r.get("name")) == name
             and str(r.get("aggregation") or "") == aggregation
             and _norm_filter(r.get("filter")) == filter_text]
    if column is not None:
        cands = [r for r in cands
                 if str(r.get("source_column") or "") == str(column)]
    return cands[0] if cands else {}


def _find_field(rows: list[dict], spec: dict) -> dict:
    return next((r for r in rows
                 if str(r.get("name")) == str(spec.get("name"))
                 and str(r.get("source_column") or "")
                 == str(spec.get("source_column") or "")), {})


def compare_fact_parity(fixture: dict, base_snapshot: dict,
                        current_snapshot: dict) -> dict:
    """事实级比对：parity 必须同时命中基线/空库；expected_new 归 expected；
    未声明的多出项 = regression（防止语义层悄悄漂移）。"""
    fact = fixture["shared_fact"]["code"]
    parity = fixture.get("parity") or {}
    expected_new = fixture.get("expected_new") or {}
    base_metrics = _metrics_for(base_snapshot, fact)
    cur_metrics = _metrics_for(current_snapshot, fact)
    base_fields = _fields_for(base_snapshot, fact)
    cur_fields = _fields_for(current_snapshot, fact)
    out = {"fact": fact, "matched": [], "expected": [], "regression": []}

    declared_metrics = {str(s.get("name")) for s in parity.get("metrics") or []}
    declared_metrics |= {str(x) for x in expected_new.get("metrics") or []}
    for spec in parity.get("metrics") or []:
        b, c = _find_metric(base_metrics, spec), _find_metric(cur_metrics, spec)
        if not b:
            out["regression"].append({"kind": "baseline_metric_missing", "spec": spec})
            continue
        if not c:
            out["regression"].append({"kind": "e2e_metric_missing", "spec": spec})
            continue
        # 单位/类型/可加性本来就要 answers.metrics 才完整；空库 E2E 不传 answers，
        # 因此这些字段的差异归 expected（结构语义仍必须一致）。
        metadata = {k: (b.get(k), c.get(k))
                    for k in ("data_type", "unit", "additivity")
                    if str(b.get(k) or "") != str(c.get(k) or "")}
        if metadata:
            out["expected"].append({
                "kind": "metric_metadata_needs_answers",
                "name": spec.get("name"), "diff": metadata,
                "reason": "data_type/unit/additivity 需 answers.metrics；E2E 空库不传"})
        out["matched"].append({"kind": "metric", "name": spec.get("name")})
        if str(b.get("code")) != str(c.get("code")):
            out["expected"].append({
                "kind": "metric_code_generated", "name": spec.get("name"),
                "baseline_code": b.get("code"), "e2e_code": c.get("code"),
                "reason": "中文别名稳定 code（task_0003）与 seed code 不同属预期"})
    for row in cur_metrics:
        if str(row.get("name")) not in declared_metrics:
            out["regression"].append({"kind": "undeclared_metric",
                                      "name": row.get("name"),
                                      "code": row.get("code")})
    for name in expected_new.get("metrics") or []:
        if not any(str(m.get("name")) == str(name) for m in cur_metrics):
            out["regression"].append({"kind": "expected_new_metric_missing",
                                      "name": name})
        else:
            out["expected"].append({"kind": "expected_new_metric", "name": name,
                                    "reason": "fixture.expected_new 声明的新增指标"})

    declared_fields = {str(s.get("name")) for s in parity.get("fields") or []}
    declared_fields |= {str(x) for x in expected_new.get("fields") or []}
    for spec in parity.get("fields") or []:
        b, c = _find_field(base_fields, spec), _find_field(cur_fields, spec)
        if not b:
            out["regression"].append({"kind": "baseline_field_missing", "spec": spec})
        elif not c:
            out["regression"].append({"kind": "e2e_field_missing", "spec": spec})
        else:
            out["matched"].append({"kind": "field", "name": spec.get("name")})
    for row in cur_fields:
        if str(row.get("name")) not in declared_fields:
            out["regression"].append({"kind": "undeclared_field",
                                      "name": row.get("name"),
                                      "code": row.get("code")})
    for name in expected_new.get("fields") or []:
        if not any(str(f.get("name")) == str(name) for f in cur_fields):
            out["regression"].append({"kind": "expected_new_field_missing",
                                      "name": name})
        else:
            out["expected"].append({"kind": "expected_new_field", "name": name,
                                    "reason": "fixture.expected_new 声明的新增字段"})
    return out



def compare_dimension_parity(fixture: dict, base_snapshot: dict,
                             current_snapshot: dict) -> dict:
    """维度链接比对（fact_dimension）；late 维度单独成 fixture 时也走这里。"""
    fact = fixture["shared_fact"]["code"]
    parity = fixture.get("parity") or {}
    expected_new = fixture.get("expected_new") or {}
    base_dims = _dimension_links(base_snapshot, fact)
    cur_dims = _dimension_links(current_snapshot, fact)
    out = {"fact": fact, "matched": [], "expected": [], "regression": []}
    declared = {str(s.get("dimension")) for s in parity.get("dimensions") or []}
    declared |= {str(x) for x in expected_new.get("dimensions") or []}
    for spec in parity.get("dimensions") or []:
        required = {k: spec.get(k) for k in ("fact_key", "dimension_key", "join_type")
                    if spec.get(k) is not None}

        def _hit(rows):
            for row in rows:
                if str(row.get("dimension")) != str(spec.get("dimension")):
                    continue
                if all(str(row.get(k) or "") == str(v)
                       for k, v in required.items()):
                    return row
            return {}

        b, c = _hit(base_dims), _hit(cur_dims)
        if not b:
            out["regression"].append({"kind": "baseline_dimension_missing",
                                      "spec": spec})
        elif not c:
            out["regression"].append({"kind": "e2e_dimension_missing", "spec": spec})
        else:
            out["matched"].append({"kind": "dimension",
                                   "dimension": spec.get("dimension")})
    for row in cur_dims:
        if str(row.get("dimension")) not in declared:
            out["regression"].append({"kind": "undeclared_dimension",
                                      "dimension": row.get("dimension")})
    for name in expected_new.get("dimensions") or []:
        if not any(str(d.get("dimension")) == str(name) for d in cur_dims):
            out["regression"].append({"kind": "expected_new_dimension_missing",
                                      "dimension": name})
        else:
            out["expected"].append({"kind": "expected_new_dimension",
                                    "dimension": name,
                                    "reason": "fixture.expected_new 声明的新增维度链接"})
    return out


def compare_binding_parity(fixture: dict, base_snapshot: dict,
                           current_snapshot: dict) -> dict:
    """binding 语义：同一事实 → 同一服务；映射只落已登记事实表。"""
    fact = fixture["shared_fact"]["code"]
    out = {"fact": fact, "matched": [], "expected": [], "regression": []}

    def _pick(snapshot):
        return [b for b in snapshot.get("bindings") or []
                if str(b.get("object_type")) == "fact"
                and str(b.get("object_code")) == fact]

    base, cur = _pick(base_snapshot), _pick(current_snapshot)
    if not base:
        out["regression"].append({"kind": "baseline_binding_missing", "fact": fact})
        return out
    if not cur:
        out["regression"].append({"kind": "e2e_binding_missing", "fact": fact})
        return out
    b, c = base[0], cur[0]
    drift = {k: (b.get(k), c.get(k)) for k in ("service_name", "binding_type")
             if str(b.get(k) or "") != str(c.get(k) or "")}
    if drift:
        out["regression"].append({"kind": "binding_drift", "fact": fact,
                                  "drift": drift})
    else:
        out["matched"].append({"kind": "binding", "fact": fact})
    fact_tables = set()
    for row in current_snapshot.get("facts") or []:
        if str(row.get("code")) == fact:
            fact_tables = {(t.get("schema"), t.get("table"))
                           for t in row.get("tables") or []}
    for mapping in c.get("mappings") or []:
        key = (mapping.get("schema"), mapping.get("table"))
        if fact_tables and key not in fact_tables:
            out["regression"].append({"kind": "mapping_outside_fact_tables",
                                      "mapping": mapping})
    return out


def compare_page_parity(fixture: dict, base_snapshot: dict,
                        current_snapshot: dict) -> dict:
    """页面语义：场景页有 SQL、事实/维度/服务页齐全。"""
    fact = fixture["shared_fact"]["code"]
    out = {"fact": fact, "matched": [], "expected": [], "regression": []}
    pages = {str(p.get("slug")): p for p in current_snapshot.get("pages") or []}

    def _require(slug: str, page_type: str) -> None:
        page = pages.get(slug)
        if not page:
            out["regression"].append({"kind": "page_missing", "slug": slug})
        elif str(page.get("page_type")) != page_type:
            out["regression"].append({"kind": "page_type_drift", "slug": slug,
                                      "expected": page_type,
                                      "current": page.get("page_type")})
        else:
            out["matched"].append({"kind": "page", "slug": slug})

    _require("analytics/fact/%s" % fact, "analytics:Fact")
    for spec in (fixture.get("parity") or {}).get("dimensions") or []:
        _require("analytics/dimension/%s" % spec.get("dimension"), "analytics:Dimension")
    e2e_scenarios = {str(s.get("id")) for s in current_snapshot.get("scenarios") or []}
    for sid in sorted(e2e_scenarios):
        slug = "analytics/scenario/%s" % sid
        page = pages.get(slug)
        if not page:
            out["regression"].append({"kind": "page_missing", "slug": slug})
        elif not page.get("has_sql"):
            out["regression"].append({"kind": "scenario_page_without_sql", "slug": slug})
        else:
            out["matched"].append({"kind": "page", "slug": slug})
    return out


def diff_semantics(base, current, path: str = "", out: list | None = None) -> list[dict]:
    """结构 diff（列表整体比 canonical JSON）；返回 path + 两侧摘要。"""
    out = [] if out is None else out
    if type(base) is not type(current):
        out.append({"path": path or "$", "baseline": type(base).__name__,
                    "current": type(current).__name__})
        return out
    if isinstance(base, dict):
        for key in sorted(set(base) | set(current)):
            child = "%s.%s" % (path, key) if path else str(key)
            if key not in base or key not in current:
                out.append({"path": child,
                            "baseline": "present" if key in base else "missing",
                            "current": "present" if key in current else "missing"})
            else:
                diff_semantics(base[key], current[key], child, out)
        return out
    if isinstance(base, list):
        if _canon(base) != _canon(current):
            out.append({"path": path or "$",
                        "baseline": "len=%d sha=%s" % (len(base), _sha(_canon(base))),
                        "current": "len=%d sha=%s" % (len(current), _sha(_canon(current)))})
        return out
    if base != current:
        out.append({"path": path or "$", "baseline": base, "current": current})
    return out


def classify_drift(drift: list[dict]) -> dict:
    """生产基线漂移：任何结构差异都是 regression（需显式刷新基线）。"""
    return {"expected": [], "regression": list(drift)}


def build_baseline(kb: str) -> dict:
    """只读生成基线（写文件由 `write_baseline`/CLI 完成）。"""
    snapshot = semantic_snapshot(kb, include_pages=True)
    return {
        "shape": SHAPE,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "meta": {
            "db": db_name(),
            "kb_name": manifest()["kb"]["source_name"],
            "counts": table_counts(),
            "note": ("修复后 bodhi KB 的只读语义基线（v1.5 形状）；"
                     "刷新需显式 BODHI_WRITE_ANALYTICS_E2E_BASELINE=1"),
        },
        "semantics": snapshot,
    }


def write_baseline(kb: str) -> Path:
    data = build_baseline(kb)
    BASELINE.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n",
                        encoding="utf-8")
    return BASELINE


# ---------------------------------------------------------------------------
# live 执行原语（MCP = 真实系统执行；本文件不替代工具写库）
# ---------------------------------------------------------------------------
def save_scenario(client, row: dict, kb: str) -> dict:
    """经 MCP `scenario_save` 建/更新场景（dry_run=False 只在 live 用例里）。"""
    manifest_fact = manifest()["fact"]
    body = {
        "kb_id": kb,
        "name": row["name"],
        "intent": row.get("intent") or "",
        "description": row.get("description") or "",
        "source_sql": row["source_sql"],
        "service_name": manifest()["services"]["service_name"],
        "scenario_id": row["scenario_id"],
        "dry_run": True,
        "confirm": False,
        "max_rows": 5,
    }
    if row.get("create_fact"):
        body.update({
            "fact_id": manifest_fact["fact_id"],
            "fact_name": manifest_fact["name"],
            "grain": manifest_fact["grain"],
            "fact_table": dict(manifest_fact["table"]),
        })
    else:
        body.update({
            "fact_id": manifest_fact["fact_id"],
            "fact_table": dict(manifest_fact["table"]),
        })
    preview = client.call("scenario_save", body)
    body.update({"dry_run": False, "confirm": True})
    applied = client.call("scenario_save", body)
    return {"preview": preview, "applied": applied}


def plan_scenario(client, scenario_id: str, fact_id: str = "",
                  answers: dict | None = None) -> dict:
    return client.call("scenario_semantic_plan", {
        "scenario_id": scenario_id,
        "fact_id": fact_id,
        "answers": answers if answers is not None else {},
    })


def apply_scenario(client, scenario_id: str, kb: str, plan: dict,
                   answers: dict | None = None) -> dict:
    body = {"scenario_id": scenario_id, "kb_id": kb,
            "plan_id": plan["plan_id"], "answers": answers if answers is not None else {},
            "confirm": True, "dry_run": False}
    if plan.get("plan", {}).get("fact_id"):
        body["fact_id"] = plan["plan"]["fact_id"]
    return client.call("scenario_semantic_apply", body)


def validate_scenario(client, scenario_id: str) -> dict:
    return client.call("scenario_semantic_validate", {"scenario_id": scenario_id})


def create_dimension(spec: dict, kb: str) -> dict:
    """analytics-admin /api/row 逐行 upsert + 投影维度页（真实管理入口）。"""
    receipts = [admin_upsert(item["table"], item["values"])
                for item in spec["upserts"]]
    try:
        synced = admin_sync(kb, kind="dimension", ids=[spec["dimension_id"]])
    except E2EStateError as exc:  # 管理台同步失败不吞：维度页是 E2E 断言的一部分
        synced = {"ok": False, "error": str(exc)}
    return {"dimension_id": spec["dimension_id"], "rows": receipts,
            "sync": synced}


def tools(client) -> list[str]:
    return sorted(client.tools())


def batch_supported(client) -> bool:
    return "scenario_ids" in _schema_props(client, "scenario_semantic_plan")


def _schema_props(client, name: str) -> dict:
    res = client._post({"jsonrpc": "2.0", "id": 9, "method": "tools/list",
                        "params": {}})
    for tool in (res.get("result") or {}).get("tools") or []:
        if tool.get("name") == name:
            return dict(((tool.get("inputSchema") or {}).get("properties") or {}))
    return {}


def fact_state(snapshot: dict, fact_code: str) -> dict:
    return {
        "base_metrics": sorted(m["name"] for m in _metrics_for(snapshot, fact_code)
                               if m.get("kind") == "base"),
        "derived_metrics": sorted(m["name"] for m in _metrics_for(snapshot, fact_code)
                                  if m.get("kind") == "derived"),
        "fields": sorted(f["name"] for f in _fields_for(snapshot, fact_code)),
        "dimensions": sorted(d["dimension"] for d in _dimension_links(snapshot, fact_code)),
    }


def scenario_page(kb: str, scenario_id: str) -> dict:
    rows = _rows(
        "SELECT slug, title, page_type, "
        "COALESCE(page_metadata->'ontology'->'attributes', '{}'::jsonb)::text AS attrs "
        "FROM wiki_pages WHERE knowledge_base_id=%s AND deleted_at IS NULL "
        "AND slug=%s" % (_q(kb), _q("analytics/scenario/%s" % scenario_id)))
    if not rows:
        return {}
    row = rows[0]
    try:
        attrs = json.loads(row.get("attrs") or "{}")
    except Exception:  # noqa: BLE001
        attrs = {}
    return {"slug": row.get("slug"), "title": row.get("title"),
            "page_type": row.get("page_type"), "attrs": attrs}


def page_count(kb: str, slug_prefix: str = "analytics/") -> int:
    rows = _rows("SELECT count(*) AS n FROM wiki_pages WHERE knowledge_base_id=%s "
                 "AND deleted_at IS NULL AND slug LIKE %s"
                 % (_q(kb), _q(slug_prefix + "%")))
    return int((rows[0] or {}).get("n") or 0)


# ---------------------------------------------------------------------------
# CLI：基线生成 / 空库断言（只读或 e2e_ 前缀）
# ---------------------------------------------------------------------------
def _main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "baseline":
        if env("BODHI_WRITE_ANALYTICS_E2E_BASELINE") != "1":
            print("refused: set BODHI_WRITE_ANALYTICS_E2E_BASELINE=1 (read-only DB required)")
            return 2
        if db_name() != PRODUCTION_DB:
            print("refused: baseline 只从生产修复库只读生成；当前 BODHI_DB_NAME=%r"
                  % db_name())
            return 2
        kid = source_kb_id()
        data = build_baseline(kid)
        BASELINE.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n",
                            encoding="utf-8")
        print(json.dumps({"ok": True, "path": str(BASELINE),
                          "sha": snapshot_sha(data["semantics"]),
                          "counts": data["meta"]["counts"]},
                         ensure_ascii=False))
        return 0
    if cmd == "check-empty":
        print(json.dumps(assert_empty_analytics(), ensure_ascii=False))
        print(json.dumps(assert_empty_pages(kb_id()), ensure_ascii=False))
        return 0
    if cmd == "purge":
        kid, _ = require_e2e_kb()
        print(json.dumps(reset_e2e_state(kid), ensure_ascii=False, default=str))
        return 0
    print("usage: python tests/agent_e2e/analytics_e2e.py "
          "baseline|check-empty|purge")
    return 2


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))

