"""自助取数分析 · 配置读取与 wiki 只读投影（零第三方依赖）。

职责边界
--------
* **配置真源**：PostgreSQL `analytics` schema（见 `sql/analytics/001_schema.sql`）；
* **wiki 页**：投影 Fact / Dimension / StandardQueryScenario / active MCP 服务四类页面；
* **映射**（binding / field_mapping / enum_mapping / scenario_join / scenario_filter）
  只在管理界面与校验中使用，**不生成知识页**；
* 代码只认表/列/类型，不写死任何业务对象名；业务数据在 SQL 种子或管理界面里。

页面同步
--------
    import ke_analytics
    ke_analytics.sync_pages(kb_id="<kb>", kind="all", dry_run=False)  # 旧入口（显式 KB）
    ke_analytics.sync_projection(dry_run=False)                        # 自动 fanout 入口

KB 投影
-------
`analytics.kb_projection` 记录 **fact / dimension 与知识库的多对多关系**
（迁移见 `sql/analytics/021_kb_projection.sql`）：同步时按关系表自动 fanout，
不用再逐个手填 `kb_id`。`scenario` 不进入多 KB 自动投影 —— 只写调用方显式
指定的目标 KB；`service` 页与图关系跟随本次每个 KB 一起同步。

同步是**幂等**的：按 `(kb_id, slug)` 更新页面；不会删除已有映射页/其它页。
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
from functools import lru_cache
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import ke_db  # noqa: E402

# 与 ontology/sources/analytics.ttl 的 analytics:databaseType 注释、SQL CHECK 同步
DB_TYPES = ("oceanbase", "gaussdb", "hetu", "postgresql", "mysql")
DB_TYPE_LABELS = {
    "oceanbase": "OceanBase",
    "gaussdb": "GaussDB",
    "hetu": "河图",
    "postgresql": "PostgreSQL",
    "mysql": "MySQL",
}

PUBLIC_PROMPT = """## 公共使用提示

本页只描述语义（对象、指标、字段、维度、层次）；物理映射不在知识页里。
页面上的映射接口：

- 事实/维度：`mapping_object_type`（fact｜dimension）+ `mapping_object_id`（内部对象 ID）；
- MCP 服务：`mapping_service_id`（analytics 服务 ID）+ `platform_mcp_service_id`（平台 ID，可选）+ `database_type`；
- 选事实：调用 `fact_match(metrics=..., fact_tables=..., filters=..., group_by=..., classification_fields=..., intent=...)`；`decision=confident` 才继续；
- 物理映射：调用 `mapping_lookup(mapping_object_type=..., mapping_object_id=..., mapping_service_id=...)`；
- 先确认 mapping，再调用 `scenario_lookup(mapping_object_id=..., mapping_service_id=..., intent=...)`；
- `status=mapped` 继续；`formula_only` 用 `levels[].formula_sql` 继续（bindings 为空不等于缺映射）；`missing` 停止并检查 ID/服务；
- 管理台：`analytics-admin` 的 `binding` / `field_mapping` / `enum_mapping`；接口视图只读。

不要从本页猜物理表名或列名；不要用页面 slug、标题或旧 ID 叫法调用 mapping_lookup。"""


def _tz_expr(key: str, timezone: str, database_type: str) -> str:
    if not timezone:
        return key
    if database_type == "mysql":
        return "CONVERT_TZ(%s, '+00:00', '%s')" % (key, timezone)
    return "(%s AT TIME ZONE '%s')" % (key, timezone)


@lru_cache(maxsize=256)
def render_formula(formula_kind: str, database_type: str, key: str,
                   params_json: str = "{}", formula_version: str = "") -> str:
    """把维度层级公式渲染成目标库 SQL 表达式（公式缓存，不缓存查询结果）。

    缓存键 = (formula_kind, database_type, key, normalized_params, formula_version)；
    `formula_version` 由调用方传层级配置 hash，配置变更即失效。
    """
    kind = (formula_kind or "direct").strip().lower()
    db = (database_type or "postgresql").strip().lower()
    try:
        params = json.loads(params_json or "{}")
    except Exception:  # noqa: BLE001
        params = {}
    if kind == "direct":
        return key
    timezone = str(params.get("timezone") or "")
    expr = _tz_expr(key, timezone, db)
    if kind == "date":
        return "date(%s)" % expr
    if kind == "hour":
        return "hour(%s)" % expr if db == "mysql" else "extract(hour from %s)" % expr
    if kind == "date_trunc":
        unit = str(params.get("unit") or "day")
        if db == "mysql":
            return "date(%s)" % expr
        return "date_trunc('%s', %s)" % (unit, expr)
    # custom 只允许受控 {key} 占位，不做任意 SQL 拼接
    template = str(params.get("template") or "{key}")
    return template.replace("{key}", expr)


def _s(value: Any) -> str:
    return "" if value is None else str(value)


def _json(value: Any, default):
    """psql_csv 把 jsonb 取成字符串；兼容已是 list/dict 的调用方。"""
    if value is None or value == "":
        return default
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(str(value))
    except Exception:  # noqa: BLE001
        return default


def _q(value: str) -> str:
    """SQL 字符串字面量（只用于内部已校验的表/ID）。"""
    return ke_db.sql_str(value)


# ---------------------------------------------------------------------------
# 事实选择：通用文本相似度（不写死任何业务对象名）
# ---------------------------------------------------------------------------
FACT_MATCH_WEIGHTS = {
    "metrics": 0.45,
    "fact_tables": 0.20,
    "intent": 0.20,
    "fields": 0.10,
    "filters": 0.05,
}
FACT_MATCH_CONFIDENT_SCORE = 0.55
FACT_MATCH_CONFIDENT_MARGIN = 0.08


def _normalize_text(value: Any) -> str:
    text = "" if value is None else str(value)
    return re.sub(r"[\s\u3000·、，,。.（）()【】\[\]:：;；\-—_/]+", "", text.lower())


def _ngrams(text: str, n: int = 3) -> dict[str, int]:
    cleaned = re.sub(r"\s+", "", text or "")
    if len(cleaned) < n:
        return {cleaned: 1} if cleaned else {}
    grams: dict[str, int] = {}
    for i in range(len(cleaned) - n + 1):
        gram = cleaned[i:i + n]
        grams[gram] = grams.get(gram, 0) + 1
    return grams


def _lexical_similarity(text_a: str, text_b: str) -> float:
    """字符 3-gram 余弦；中文不需要分词，且不依赖外部模型。"""
    a, b = _ngrams(_normalize_text(text_a)), _ngrams(_normalize_text(text_b))
    if not a or not b:
        return 0.0
    common = set(a) & set(b)
    dot = sum(a[g] * b[g] for g in common)
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    return dot / (na * nb) if na and nb else 0.0


def _term_score(term: str, text: str) -> float:
    """精确/包含优先，否则 3-gram 余弦；返回 0..1。"""
    t, s = _normalize_text(term), _normalize_text(text)
    if not t or not s:
        return 0.0
    if t == s:
        return 1.0
    if t in s or s in t:
        return 0.9
    return min(1.0, _lexical_similarity(t, s))


def _split_terms(value: Any) -> list[str]:
    """把数组/逗号/顿号/换行文本统一成去重词条；保留中文短语。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        raw = [str(x) for x in value]
    else:
        raw = re.split(r"[,，、;；|\n\r]+", str(value))
    out: list[str] = []
    seen = set()
    for item in raw:
        term = str(item).strip()
        key = _normalize_text(term)
        if term and key and key not in seen:
            seen.add(key)
            out.append(term)
    return out


def _best_term_match(term: str, rows: list[dict], text_key: str = "match_text") -> dict:
    best = {"score": 0.0, "row": None, "term": term}
    for row in rows or []:
        score = _term_score(term, str(row.get(text_key) or ""))
        if score > best["score"]:
            best = {"score": score, "row": row, "term": term}
    return best


def _group_match(terms: list[str], rows: list[dict]) -> dict:
    """一个词条组的最佳命中；覆盖率和平均分共同决定组得分。"""
    terms = [t for t in terms if t]
    if not terms or not rows:
        return {"score": 0.0, "hits": [], "coverage": 0.0, "provided": bool(terms)}
    hits = [_best_term_match(t, rows) for t in terms]
    matched = [h for h in hits if h["score"] > 0]
    score = sum(h["score"] for h in hits) / len(hits)
    coverage = len(matched) / len(hits)
    # 未命中词条不能被平均分掩盖
    return {"score": score * (0.5 + 0.5 * coverage),
            "hits": [h for h in hits if h["row"]],
            "coverage": coverage, "provided": True}


def _score_fact_profile(profile: dict, inputs: dict) -> dict:
    groups = {}
    for group, weight in FACT_MATCH_WEIGHTS.items():
        terms = inputs.get(group) or []
        result = _group_match(terms, profile.get(group) or [])
        if result.get("provided") and result.get("hits"):
            groups[group] = dict(result, weight=weight)
    supplied = [g for g in FACT_MATCH_WEIGHTS if inputs.get(g)]
    total_weight = sum(FACT_MATCH_WEIGHTS[g] for g in supplied)
    if not total_weight:
        return {"score": 0.0, "groups": groups, "strong_hits": 0}
    score = sum(groups[g]["score"] * FACT_MATCH_WEIGHTS[g] for g in groups) / total_weight
    strong_hits = sum(1 for g in groups for h in groups[g]["hits"]
                      if h["score"] >= 0.75)
    return {"score": round(score, 6), "groups": groups, "strong_hits": strong_hits}


def _cell(value: Any) -> str:
    """Markdown 单元格转义（表格里不能出现裸 | 与换行）。"""
    return (_s(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")).strip()


def _qualified(schema: Any, table: Any) -> str:
    s, t = _s(schema).strip(), _s(table).strip()
    if s and t:
        return "%s.%s" % (s, t)
    return t or s


def _code_block(value: Any) -> str:
    text = _s(value).strip()
    if not text:
        return ""
    if "```" in text:
        return text
    return "```sql\n%s\n```" % text


def _table(headers: list[str], rows: list[list[Any]]) -> list[str]:
    out = ["| " + " | ".join(headers) + " |",
           "|" + "|".join(["---"] * len(headers)) + "|"]
    for row in rows:
        out.append("| " + " | ".join(_cell(v) for v in row) + " |")
    return out


# ---------------------------------------------------------------------------
# 配置读取（只读）
# ---------------------------------------------------------------------------
def fact_dimension_paths(fact_id: str = "") -> list[dict]:
    """事实→维度实例通路；一个事实可返回多行（同一类维度可有多个实例）。"""
    where = " WHERE fact_id = %s" % _q(fact_id) if fact_id else ""
    rows = ke_db.psql_csv(
        "SELECT fact_id, fact_code, fact_name, dimension_id, dimension_code, "
        "       dimension_name, key_code, role, sort_order, level_count, level_names "
        "  FROM analytics.v_fact_dimension_path%s "
        " ORDER BY fact_id, sort_order, dimension_id" % where)
    for row in rows:
        row["level_names"] = _json(row.get("level_names"), [])
        row["level_count"] = int(row.get("level_count") or 0)
        row["sort_order"] = int(row.get("sort_order") or 0)
    return rows


def _mapping_identity(object_type: str, object_id: str) -> dict:
    """页面 ID/type 只从 v_mapping_interface 投影，不人工维护第二套。"""
    rows = ke_db.psql_csv(
        "SELECT mapping_object_type, mapping_object_id "
        "  FROM analytics.v_mapping_interface "
        " WHERE mapping_object_type=%s AND mapping_object_id=%s LIMIT 1"
        % (_q(object_type), _q(object_id)))
    return rows[0] if rows else {}


def _mapping_services(object_type: str, object_id: str) -> list[dict]:
    return ke_db.psql_csv(
        "SELECT DISTINCT b.service_id, s.service_name, s.database_type "
        "  FROM analytics.binding b "
        "  JOIN analytics.mcp_service s ON s.service_id=b.service_id "
        " WHERE b.object_type=%s AND b.object_id=%s AND b.status='active' "
        "   AND s.status='active' ORDER BY b.service_id"
        % (_q(object_type), _q(object_id)))


def _fact_trace_spec(fact_id: str) -> dict:
    """019 归因投影；旧库尚未执行 019 时返回空，不影响事实页。"""
    try:
        relations = ke_db.psql_csv(
            "SELECT * FROM analytics.v_fact_relation "
            " WHERE from_fact_id=%s AND status='active' "
            " ORDER BY relation_id" % _q(fact_id))
        traces = ke_db.psql_csv(
            "SELECT * FROM analytics.v_metric_trace "
            " WHERE fact_id=%s AND status='active' "
            " ORDER BY metric_name, trace_id" % _q(fact_id))
        operands = ke_db.psql_csv(
            "SELECT o.derived_metric_id, dm.name AS derived_name, o.ordinal, "
            "       o.operand_metric_id, o.operand_kind, o.operand_role, "
            "       o.coefficient, o.expression_piece, "
            "       COALESCE(bm.name, dm2.name, o.operand_metric_id) AS operand_name "
            "  FROM analytics.derived_metric_operand o "
            "  JOIN analytics.derived_metric dm ON dm.metric_id=o.derived_metric_id "
            "  LEFT JOIN analytics.base_metric bm "
            "    ON o.operand_kind='base_metric' AND bm.metric_id=o.operand_metric_id "
            "  LEFT JOIN analytics.derived_metric dm2 "
            "    ON o.operand_kind='derived_metric' AND dm2.metric_id=o.operand_metric_id "
            " WHERE dm.fact_id=%s ORDER BY dm.name, o.ordinal" % _q(fact_id))
    except Exception:  # noqa: BLE001
        return {"relations": [], "traces": [], "operands": []}
    for row in relations:
        row["join_keys"] = _json(row.get("join_keys"), [])
    for row in traces:
        row["join_keys"] = _json(row.get("join_keys"), [])
        row["path"] = _json(row.get("path"), [])
    return {"relations": relations, "traces": traces, "operands": operands}


def fact_spec(fact_id: str) -> dict:
    rows = ke_db.psql_csv(
        "SELECT * FROM analytics.v_fact_spec WHERE fact_id = %s LIMIT 1" % _q(fact_id))
    if not rows:
        raise KeyError("fact 不存在：%s" % fact_id)
    spec = dict(rows[0])
    for key in ("base_metrics", "derived_metrics", "fact_fields", "dimensions"):
        spec[key] = _json(spec.get(key), [])
    spec.update(_fact_trace_spec(fact_id))
    spec["scenarios"] = ke_db.psql_csv(
        "SELECT scenario_id, scenario_name, sort_order, note, status "
        "  FROM analytics.v_scenario_fact WHERE fact_id=%s AND status='active' "
        " ORDER BY sort_order, scenario_id" % _q(fact_id))
    spec["mapping_services"] = _mapping_services("fact", fact_id)
    identity = _mapping_identity("fact", fact_id)
    spec["mapping_object_type"] = identity.get("mapping_object_type") or "fact"
    spec["mapping_object_id"] = identity.get("mapping_object_id") or fact_id
    return spec


def dimension_spec(dimension_id: str) -> dict:
    rows = ke_db.psql_csv(
        "SELECT * FROM analytics.v_dimension_spec WHERE dimension_id = %s LIMIT 1"
        % _q(dimension_id))
    if not rows:
        raise KeyError("dimension 不存在：%s" % dimension_id)
    spec = dict(rows[0])
    for key in ("levels", "attributes", "facts"):
        spec[key] = _json(spec.get(key), [])
    spec["mapping_services"] = _mapping_services("dimension", dimension_id)
    identity = _mapping_identity("dimension", dimension_id)
    spec["mapping_object_type"] = identity.get("mapping_object_type") or "dimension"
    spec["mapping_object_id"] = identity.get("mapping_object_id") or dimension_id
    return spec


def scenario_spec(scenario_id: str) -> dict:
    rows = ke_db.psql_csv(
        "SELECT * FROM analytics.v_scenario_detail WHERE scenario_id = %s LIMIT 1"
        % _q(scenario_id))
    if not rows:
        raise KeyError("scenario 不存在：%s" % scenario_id)
    spec = dict(rows[0])
    for key in ("joins", "filters", "facts", "common_services"):
        spec[key] = _json(spec.get(key), [])
    spec["sql_semantics"] = _json(spec.get("sql_semantics"), {})
    return spec


def list_ids(kind: str) -> list[str]:
    """列出可投影对象 id：fact / dimension / scenario。"""
    table, column = {
        "fact": ("analytics.fact", "fact_id"),
        "dimension": ("analytics.dimension", "dimension_id"),
        "scenario": ("analytics.scenario", "scenario_id"),
    }.get(kind, ("", ""))
    if not table:
        raise ValueError("kind 只能是 fact / dimension / scenario")
    rows = ke_db.psql_csv(
        "SELECT %s AS id FROM %s WHERE status = 'active' ORDER BY 1" % (column, table))
    return [str(r["id"]) for r in rows]


# ---------------------------------------------------------------------------
# 事实选择：从指标/事实表/场景/字段/筛选词条汇总到 Fact 排名
# ---------------------------------------------------------------------------
def _load_fact_match_profiles() -> list[dict]:
    """读取 active Fact 的匹配画像；只读，不写库。"""
    facts = ke_db.psql_csv(
        "SELECT f.fact_id, f.code, f.name, f.description, f.grain "
        "  FROM analytics.fact f WHERE f.status='active' ORDER BY f.fact_id")
    tables = ke_db.psql_csv(
        "SELECT fact_id, table_id, source_schema, source_table, role "
        "  FROM analytics.fact_table WHERE status='active' "
        " ORDER BY fact_id, sort_order, table_id")
    catalog = ke_db.psql_csv(
        "SELECT b.fact_id, 'base_metric' AS kind, b.metric_id AS item_id, "
        "       b.code, b.name, b.description, b.aggregation AS role, "
        "       b.filter_expression AS extra, b.synonyms "
        "  FROM analytics.base_metric b WHERE b.status='active' UNION ALL "
        "SELECT d.fact_id, 'derived_metric', d.metric_id, d.code, d.name, "
        "       d.description, d.expression_language, d.expression, d.synonyms "
        "  FROM analytics.derived_metric d WHERE d.status='active' UNION ALL "
        "SELECT x.fact_id, 'fact_field', x.field_id, x.code, x.name, "
        "       x.description, x.role, x.data_type, x.synonyms "
        "  FROM analytics.fact_field x WHERE x.status='active'")
    dimensions = ke_db.psql_csv(
        "SELECT fact_id, dimension_id, dimension_name, dimension_code, "
        "       coalesce(level_names::text, '[]') AS level_names "
        "  FROM analytics.v_fact_dimension_path WHERE status='active'")
    scenarios = ke_db.psql_csv(
        "SELECT sf.fact_id, s.scenario_id, s.name, s.description "
        "  FROM analytics.scenario s "
        "  JOIN analytics.scenario_fact sf ON sf.scenario_id=s.scenario_id "
        " WHERE s.status='active' AND sf.status='active'")
    mappings = ke_db.psql_csv(
        "SELECT mapping_object_id AS fact_id, mapping_service_id, "
        "       service_name, database_type FROM analytics.v_mapping_interface "
        " WHERE mapping_object_type='fact' AND binding_status='active' "
        "   AND service_status='active'")
    profiles = {}
    for row in facts:
        fid = str(row.get("fact_id") or "")
        if not fid:
            continue
        profiles[fid] = {
            "fact": row,
            "metrics": [], "fact_tables": [], "intent": [],
            "fields": [], "filters": [], "services": [],
        }
    for row in catalog:
        profile = profiles.get(str(row.get("fact_id") or ""))
        if not profile:
            continue
        text = " ".join(_s(row.get(k)) for k in
                        ("kind", "code", "name", "description", "role", "extra",
                         "synonyms"))
        item = dict(row, match_text=text)
        # 指标词可能命中 base/derived metric，也可能命中事实字段
        # （用户用字段名表达指标）；因此 metrics 组同时收录 fact_field。
        profile["metrics"].append(item)
        if row.get("kind") not in ("base_metric", "derived_metric"):
            profile["fields"].append(item)
            if row.get("role") in ("filter", "attribute"):
                profile["filters"].append(item)
    for row in dimensions:
        profile = profiles.get(str(row.get("fact_id") or ""))
        if profile:
            profile["fields"].append(dict(
                row, kind="dimension", item_id=row.get("dimension_id"),
                match_text=" ".join(_s(row.get(k)) for k in
                                    ("dimension_name", "dimension_code", "level_names"))))
    for row in tables:
        profile = profiles.get(str(row.get("fact_id") or ""))
        if not profile:
            continue
        qualified = "%s.%s" % (_s(row.get("source_schema")), _s(row.get("source_table")))
        text = " ".join(x for x in (row.get("source_table"), qualified,
                                    row.get("table_id"),
                                    profile["fact"].get("name"),
                                    profile["fact"].get("code")) if x)
        profile["fact_tables"].append(dict(row, match_text=text))
    for row in scenarios:
        profile = profiles.get(str(row.get("fact_id") or ""))
        if profile:
            profile["intent"].append(dict(
                row, match_text=" ".join(_s(row.get(k)) for k in ("name", "description"))))
    for row in mappings:
        profile = profiles.get(str(row.get("fact_id") or ""))
        if profile:
            profile["services"].append(dict(row))
    return list(profiles.values())


def _fact_match_inputs(metrics: Any, fact_tables: Any, intent: Any,
                       filters: Any, group_by: Any,
                       classification_fields: Any) -> dict:
    intent_terms = _split_terms(intent)
    if isinstance(intent, str):
        intent_terms += [x for x in re.split(r"\s+", intent.strip()) if x]
    return {
        "metrics": _split_terms(metrics),
        "fact_tables": _split_terms(fact_tables),
        "intent": list(dict.fromkeys(intent_terms)),
        "filters": _split_terms(filters),
        "fields": list(dict.fromkeys(
            _split_terms(group_by) + _split_terms(classification_fields))),
    }


def _fact_evidence(groups: dict) -> dict:
    out = {}
    for group, data in (groups or {}).items():
        hits = []
        for hit in data.get("hits") or []:
            row = hit.get("row") or {}
            hits.append({
                "input": hit.get("term"),
                "matched_id": row.get("item_id") or row.get("scenario_id")
                              or row.get("dimension_id") or row.get("table_id"),
                "matched_name": row.get("name") or row.get("scenario_name")
                                or row.get("dimension_name") or row.get("source_table"),
                "score": round(float(hit.get("score") or 0), 3),
            })
        out[group] = {"score": round(float(data.get("score") or 0), 3),
                      "coverage": round(float(data.get("coverage") or 0), 3),
                      "hits": hits}
    return out


def _fact_match_decision(candidates: list[dict]) -> dict:
    top = candidates[0] if candidates else None
    second = candidates[1] if len(candidates) > 1 else None
    margin = ((float(top.get("score") or 0) - float(second.get("score") or 0))
              if top and second else (float(top.get("score") or 0) if top else 0.0))
    if top and top.get("score", 0) >= FACT_MATCH_CONFIDENT_SCORE \
            and margin >= FACT_MATCH_CONFIDENT_MARGIN and top.get("strong_hits", 0) > 0:
        decision = "confident"
    elif top and top.get("score", 0) >= 0.30:
        decision = "ambiguous"
    else:
        decision = "no_match"
    return {"decision": decision, "margin": round(margin, 3),
            "requires_user_confirmation": decision != "confident"}


def fact_match(metrics: Any = None, fact_tables: Any = None, intent: Any = "",
               filters: Any = None, group_by: Any = None,
               classification_fields: Any = None,
               mapping_service_id: str = "", top_k: int = 5) -> dict:
    """按指标/事实表/目的/字段/筛选词条给 active Fact 排序（只读）。

    返回 decision=confident 才可自动继续；ambiguous/no_match 必须让用户
    选择或补充信息后重算。本函数不返回物理列，只给候选与证据。
    """
    inputs = _fact_match_inputs(metrics, fact_tables, intent, filters,
                                group_by, classification_fields)
    if not any(inputs.values()):
        return {"ok": False, "error": "invalid_argument",
                "decision": "no_match", "requires_user_confirmation": True,
                "candidates": [], "excluded": [], "groups": {},
                "hint": "至少提供 metrics / fact_tables / intent / filters / "
                        "group_by / classification_fields 中的一组"}
    profiles = _load_fact_match_profiles()
    sid = (mapping_service_id or "").strip()
    candidates, excluded = [], []
    for profile in profiles:
        fact = profile["fact"]
        services = [s for s in profile.get("services") or []
                    if not sid or s.get("mapping_service_id") == sid]
        if not services:
            excluded.append({
                "fact_id": fact.get("fact_id"), "code": fact.get("code"),
                "reason": "no_active_mapping_service" if not sid
                          else "service_mismatch",
            })
            continue
        scored = _score_fact_profile(profile, inputs)
        candidates.append({
            "fact_id": fact.get("fact_id"),
            "code": fact.get("code"),
            "name": fact.get("name"),
            "description": fact.get("description"),
            "grain": fact.get("grain"),
            "mapping_object_type": "fact",
            "mapping_object_id": fact.get("fact_id"),
            "mapping_services": [
                {"mapping_service_id": s.get("mapping_service_id"),
                 "service_name": s.get("service_name"),
                 "database_type": s.get("database_type")}
                for s in services],
            "fact_tables": [
                {"table_id": t.get("table_id"),
                 "source_schema": t.get("source_schema"),
                 "source_table": t.get("source_table"),
                 "role": t.get("role")}
                for t in profile.get("fact_tables") or []],
            "score": scored.get("score", 0.0),
            "strong_hits": scored.get("strong_hits", 0),
            "evidence": _fact_evidence(scored.get("groups") or {}),
        })
    candidates.sort(key=lambda c: (-float(c.get("score") or 0), str(c.get("fact_id"))))
    try:
        top_k = max(1, min(int(top_k or 5), 20))
    except Exception:  # noqa: BLE001
        top_k = 5
    decision = _fact_match_decision(candidates)
    hints = {
        "confident": "已唯一匹配事实；继续 mapping_lookup。",
        "ambiguous": "多个事实分数接近；请让用户选择，或补充指标/场景/分类字段后重算。",
        "no_match": "没有足够匹配；请补充指标、事实表、筛选条件或场景后重算。",
    }
    return {
        "ok": True, "decision": decision["decision"],
        "requires_user_confirmation": decision["requires_user_confirmation"],
        "candidates": candidates[:top_k],
        "excluded": excluded,
        "inputs": inputs,
        "groups_used": [g for g in FACT_MATCH_WEIGHTS if inputs.get(g)],
        "margin": decision["margin"],
        "hint": hints[decision["decision"]],
    }


def _synonyms_text(value: Any) -> str:
    """把 synonyms JSON/列表渲染成正文可读文本。"""
    items = _json(value, [])
    if isinstance(items, dict):
        items = list(items.values())
    if not isinstance(items, (list, tuple, set)):
        items = [items]
    out: list[str] = []
    for item in items:
        text = _s(item).strip()
        if text and text not in out:
            out.append(text)
    return "、".join(out) or "—"


def _value_domain_text(value: Any) -> str:
    """值域说明（给人/LLM 阅读）；空值统一显示为“—”。

    枚举物理值到业务标签的映射仍由 `analytics.enum_mapping` 负责，
    页面只展示值域描述，不把枚举映射混进事实字段表。
    """
    return _s(value).strip() or "—"


def _join_keys_text(value: Any) -> str:
    items = _json(value, [])
    if not isinstance(items, (list, tuple)):
        return "—"
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        left = _s(item.get("from_field"))
        right = _s(item.get("to_field"))
        if left and right:
            out.append("%s = %s" % (left, right))
    return "；".join(out) or "—"


def _metric_formula(metric: dict) -> str:
    """把 aggregation + measure_expression 还原成可读公式（不拼物理表名）。"""
    agg = _s(metric.get("aggregation")).lower()
    expr = _s(metric.get("measure_expression"))
    if not expr:
        expr = _s(metric.get("measure_field_id")) or "—"
    if agg == "count_distinct":
        return "count(distinct %s)" % expr
    if agg in ("sum", "avg", "min", "max", "count"):
        return "%s(%s)" % (agg, expr)
    return agg or "—"


def render_fact_page(spec: dict) -> str:
    """事实页：粒度键/维度/指标/度量与描述字段；字段带值域说明。

    `fact_field.value_domain` 只描述值域（枚举/范围/格式），供人和 LLM 阅读；
    枚举物理值映射仍由 `enum_mapping` 负责，不在本页渲染。
    """
    lines = ["# 事实：%s" % _s(spec.get("name") or spec.get("fact_id")),
             "",
             "- 粒度：%s" % _s(spec.get("grain") or "（未填写）"),
             "",
             "## 自助取数映射接口",
             "",
             "- mapping_object_type: `%s`" % _s(spec.get("mapping_object_type") or "fact"),
             "- mapping_object_id: `%s`" % _s(spec.get("mapping_object_id") or spec.get("fact_id") or "—")]
    services = spec.get("mapping_services") or []
    if services:
        lines.append("- 可用 MCP 服务：" + "；".join(
            "`%s`（mappingServiceId=`%s`，%s）" %
            (_s(s.get("service_name")), _s(s.get("service_id")),
             _s(s.get("database_type"))) for s in services))
    else:
        lines.append("- 可用 MCP 服务：（无 active binding）")
    if spec.get("description"):
        lines += ["- 说明：%s" % _s(spec["description"])]
    lines.append("")

    grain_keys = [x.strip() for x in
                  re.split(r"[,+]", _s(spec.get("grain"))) if x.strip()]
    lines += ["## 粒度键", ""]
    if grain_keys:
        lines += _table(["粒度键"], [[g] for g in grain_keys])
    else:
        lines.append("（未填写）")
    lines.append("")

    lines += ["## 基础指标", ""]
    base = spec.get("base_metrics") or []
    if base:
        lines += _table(
            ["指标", "同义词/别名", "业务定义", "公式", "单位", "聚合", "可加性",
             "过滤/口径", "编码"], [
                [m.get("name"), _synonyms_text(m.get("synonyms")),
                 m.get("description"),
                 "`%s`" % _cell(_metric_formula(m)), m.get("unit"),
                 m.get("aggregation"), m.get("additivity"),
                 m.get("filter_description") or m.get("filter_expression") or "—",
                 m.get("code")]
                for m in base])
    else:
        lines.append("（无）")
    lines.append("")

    lines += ["## 派生指标", ""]
    derived = spec.get("derived_metrics") or []
    if derived:
        lines += _table(["指标", "同义词/别名", "业务定义", "计算逻辑", "单位", "编码"], [
            [m.get("name"), _synonyms_text(m.get("synonyms")),
             m.get("description"), "`%s`" % _cell(m.get("expression")),
             m.get("unit"), m.get("code")]
            for m in derived])
    else:
        lines.append("（无）")
    lines.append("")

    relations = spec.get("relations") or []
    traces = spec.get("traces") or []
    lines += ["## 溯源关系", ""]
    if relations:
        lines += _table(
            ["指标事实", "明细事实", "关系", "基数", "join keys", "聚合说明", "证据场景", "置信度"], [
                [r.get("from_fact_name"), r.get("to_fact_name"),
                 r.get("relation_type"), r.get("cardinality"),
                 _join_keys_text(r.get("join_keys")),
                 r.get("aggregation_note") or "—",
                 r.get("source_scenario_id") or "—",
                 r.get("confidence")]
                for r in relations])
    else:
        lines.append("（无）")
    lines.append("")
    lines += ["## 指标溯源", ""]
    if traces:
        lines += _table(
            ["指标", "指标类型", "明细事实", "明细字段", "明细聚合", "证据场景", "置信度"], [
                [t.get("metric_name"), t.get("metric_kind"),
                 t.get("detail_fact_name"), t.get("detail_field_code") or "—",
                 "`%s`" % _cell(t.get("aggregation_expression")),
                 t.get("scenario_id") or "—", t.get("confidence")]
                for t in traces])
    else:
        lines.append("（无）")
    lines.append("")
    operands = spec.get("operands") or []
    lines += ["## 运算数", ""]
    if operands:
        lines += _table(["派生指标", "运算数", "类型", "角色", "系数"], [
            [o.get("derived_name"), o.get("operand_name"), o.get("operand_kind"),
             o.get("operand_role"), o.get("coefficient")]
            for o in operands])
    else:
        lines.append("（无）")
    lines.append("")

    fields = spec.get("fact_fields") or []
    measure_fields = [f for f in fields
                      if _s(f.get("semantic_role")) == "measure"]
    desc_fields = [f for f in fields
                   if _s(f.get("semantic_role")) != "measure"]
    lines += ["## 度量字段", ""]
    if measure_fields:
        lines += _table(["字段", "同义词/别名", "编码", "类型", "单位", "值域", "说明"], [
            [f.get("name"), _synonyms_text(f.get("synonyms")),
             f.get("code"), f.get("data_type"),
             f.get("unit") or "—", _value_domain_text(f.get("value_domain")),
             f.get("description")]
            for f in measure_fields])
    else:
        lines.append("（无）")
    lines.append("")

    lines += ["## 描述字段", ""]
    if desc_fields:
        lines += _table(["字段", "同义词/别名", "编码", "类型", "语义角色",
                         "单位", "值域", "枚举", "说明"], [
            [f.get("name"), _synonyms_text(f.get("synonyms")),
             f.get("code"), f.get("data_type"),
             f.get("semantic_role") or f.get("role"), f.get("unit") or "—",
             _value_domain_text(f.get("value_domain")),
             "是" if f.get("is_enum") else "否", f.get("description")]
            for f in desc_fields])
    else:
        lines.append("（无）")
    lines.append("")

    lines += ["## 维度键（语义）", ""]
    dims = spec.get("dimensions") or []
    if dims:
        lines += _table(["维度", "层级", "事实键", "维度键", "JOIN", "说明"], [
            ["[%s](wiki:analytics/dimension/%s)" % (d.get("dimension_name"), d.get("dimension_code")),
             "%s 层：%s" % (d.get("level_count"), " / ".join(_s(x) for x in (d.get("level_names") or []))),
             d.get("fact_key") or d.get("key_code") or "—",
             d.get("dimension_key") or d.get("key_code") or "—",
             d.get("join_type") or "none",
             d.get("role")]
            for d in dims])
    else:
        lines.append("（无）")
    lines += ["", "## 参考标准场景", ""]
    scenarios = spec.get("scenarios") or []
    if scenarios:
        lines += _table(["场景", "说明"], [
            ["[%s](wiki:analytics/scenario/%s)" % (s.get("scenario_name"), s.get("scenario_id")),
             s.get("note") or "—"]
            for s in scenarios])
    else:
        lines.append("（无）")
    lines += ["", PUBLIC_PROMPT]
    return "\n".join(lines).rstrip() + "\n"


def render_dimension_page(spec: dict) -> str:
    """维度页：层级 + 属性 + 取数映射；实际值在 diag 维度表/事实列。"""
    lines = ["# 维度：%s" % _s(spec.get("name") or spec.get("dimension_id")), "",
             "## 自助取数映射接口", "",
             "- mapping_object_type: `%s`" % _s(spec.get("mapping_object_type") or "dimension"),
             "- mapping_object_id: `%s`" % _s(spec.get("mapping_object_id") or spec.get("dimension_id") or "—")]
    services = spec.get("mapping_services") or []
    if services:
        lines.append("- 可用 MCP 服务：" + "；".join(
            "`%s`（mappingServiceId=`%s`，%s）" %
            (_s(s.get("service_name")), _s(s.get("service_id")),
             _s(s.get("database_type"))) for s in services))
    else:
        lines.append("- 可用 MCP 服务：（无独立 binding；按 formula_only 处理）")
    if spec.get("description"):
        lines += ["- 说明：%s" % _s(spec["description"])]
    lines += ["", "- 成员键：`%s`" % _s(spec.get("member_key") or "—"), "", "## 层级", ""]
    levels = spec.get("levels") or []
    if levels:
        lines += _table(["层级", "名称", "属性", "计算方式", "参数", "说明"], [
            [l.get("level_no"), l.get("level_name"), l.get("attribute_code"),
             l.get("formula_kind") or "direct", l.get("formula_params") or "{}",
             l.get("description")]
            for l in levels])
    else:
        lines.append("（无）")
    lines += ["", "## 维度属性", ""]
    attrs = spec.get("attributes") or []
    if attrs:
        lines += _table(["属性", "名称", "类型", "枚举", "说明"], [
            [a.get("attribute_code"), a.get("name"), a.get("data_type"),
             "是" if a.get("is_enum") else "否", a.get("description")]
            for a in attrs])
    else:
        lines.append("（无）")
    lines += ["", "## 使用该维度的事实（语义）", ""]
    facts = spec.get("facts") or []
    if facts:
        lines += _table(["事实", "事实键", "维度键", "JOIN"], [
            ["[%s](wiki:analytics/fact/%s)" % (f.get("fact_name"), f.get("fact_code")),
             f.get("fact_key") or "—", f.get("dimension_key") or "—",
             f.get("join_type") or "none"]
            for f in facts])
    else:
        lines.append("（无）")
    lines += ["", PUBLIC_PROMPT]
    return "\n".join(lines).rstrip() + "\n"


def render_scenario_note(spec: dict) -> str:
    """场景页 skos:note：固定筛选、关联路径等非数据属性展示内容。

    SQL 与语义 JSON 是数据属性，不在 note 里重复；来源事实/服务由图关系面板表达。
    """
    db_type = _s(spec.get("database_type"))
    lines = []
    if spec.get("description"):
        lines += ["- 说明：%s" % _s(spec["description"])]
    if db_type:
        lines += ["- 数据库类型：%s（%s）" % (DB_TYPE_LABELS.get(db_type, db_type), db_type)]
    if spec.get("source_locator"):
        lines += ["- 来源定位：`%s`" % _s(spec["source_locator"])]
    facts = spec.get("facts") or []
    if facts:
        lines += ["- 来源事实：%s" % "、".join(
            "[%s](wiki:analytics/fact/%s)" % (f.get("fact_name"), f.get("fact_code"))
            for f in facts)]
    if spec.get("service_name"):
        lines += ["- MCP 服务：`%s`（`%s`）" % (_s(spec.get("service_name")), _s(spec.get("service_id")))]
    if facts:
        lines += ["- 公共 MCP 服务校验：%s" % (
            "通过" if spec.get("has_common_service") in (True, "t", "true", 1) else "未通过（join/filter 存疑）")]
        if spec.get("common_services"):
            lines += ["- 公共服务候选：`%s`" % "`, `".join(_s(x) for x in spec["common_services"])]
    lines += ["## 固定筛选", ""]
    filters = spec.get("filters") or []
    if filters:
        lines += _table(["序号", "表", "字段", "条件", "含义", "必带"], [
            [f.get("seq"),
             ".".join(x for x in (_s(f.get("schema_name")), _s(f.get("table_name"))) if x),
             f.get("column_name"), "`%s`" % _cell(f.get("expression")),
             f.get("meaning"), "是" if f.get("required") else "否"]
            for f in filters])
    else:
        lines.append("（无）")
    lines += ["", "## 关联路径", ""]
    joins = spec.get("joins") or []
    if joins:
        lines += _table(["序号", "左表/字段", "右表/字段", "类型", "条件", "说明"], [
            [j.get("seq"),
             "%s.%s" % (".".join(x for x in (_s(j.get("left_schema")), _s(j.get("left_table"))) if x),
                        _s(j.get("left_column"))),
             "%s.%s" % (".".join(x for x in (_s(j.get("right_schema")), _s(j.get("right_table"))) if x),
                        _s(j.get("right_column"))),
             j.get("join_type"), j.get("condition"), j.get("note")]
            for j in joins])
    else:
        lines.append("（无）")
    return "\n".join(lines).rstrip() + "\n"


def render_scenario_page(spec: dict) -> str:
    """兼容旧调用：场景不再使用 document；返回 note 展示内容。"""
    return render_scenario_note(spec)


# ---------------------------------------------------------------------------
# KB 投影关系（fact / dimension ↔ 知识库，多对多）
# ---------------------------------------------------------------------------
# 2026-12-08 用户口径：
#   * fact / dimension 可以投影到多个知识库，关系真源是 analytics.kb_projection；
#   * scenario 不进入多 KB 自动投影：只写调用方显式指定的目标 KB；
#   * service 页与图关系跟随本次 fanout 的每个 KB 一起同步。
KB_OBJECT_TYPES = ("fact", "dimension")
KB_PROJECTION_STATUSES = ("active", "inactive")
KB_PROJECTION_SOURCES = ("manual", "backfill", "sync")
_KB_OBJECT_TABLE = {
    "fact": ("analytics.fact", "fact_id", "code"),
    "dimension": ("analytics.dimension", "dimension_id", "code"),
}
# 同步后要重建的 analytics 语义边（先删后加，避免维度减少后残留）
ANALYTICS_REL_TYPES = (
    "analytics:factUsesDimension",
    "analytics:objectUsesMcpService",
    "analytics:scenarioBasedOnFact",
    "analytics:scenarioUsesMcpService",
    "analytics:factRelation",
)


def _kb_object_columns(object_type: str) -> tuple[str, str, str]:
    """object_type → (表, ID 列, code 列)；只允许 fact / dimension。"""
    typ = (object_type or "").strip().lower()
    if typ not in _KB_OBJECT_TABLE:
        raise ValueError("object_type 只能是 fact / dimension")
    return _KB_OBJECT_TABLE[typ]


def _resolve_kb_object(object_type: str, object_id: str) -> dict:
    """canonical fact_id/dimension_id；接受 ID、code 或旧 slug。歧义时报错不猜。"""
    table, id_col, code_col = _kb_object_columns(object_type)
    typ = object_type.strip().lower()
    val = _s(object_id).strip()
    if not val:
        raise ValueError("object_id 不能为空")
    rows = ke_db.psql_csv(
        "SELECT %s AS object_id, %s AS object_code FROM %s "
        "WHERE %s=%s OR %s=%s OR ('analytics/%s/' || %s)=%s "
        "ORDER BY CASE WHEN %s=%s THEN 0 ELSE 1 END LIMIT 2"
        % (id_col, code_col, table, id_col, _q(val), code_col, _q(val),
           typ, code_col, _q(val), id_col, _q(val)))
    if not rows:
        raise ValueError("unknown_object:%s:%s" % (typ, val))
    if len(rows) > 1:
        raise ValueError("ambiguous_object:%s:%s" % (typ, val))
    return rows[0]


def _projection_lookup(object_type: str, object_id: str,
                       include_inactive: bool = False) -> dict:
    """一次查询拿到 (canonical object_id, 投影到的 KB IDs)；未知/歧义对象返回空。

    LEFT JOIN 写法：对象没有关系时也会返回一行（kb_id 为 NULL），
    这样调用方总能拿到 canonical ID 去登记新关系，不用二次查询。
    """
    table, id_col, code_col = _kb_object_columns(object_type)
    typ = object_type.strip().lower()
    val = _s(object_id).strip()
    if not val:
        return {"object_id": "", "kb_ids": [], "ambiguous": False}
    status_clause = "" if include_inactive else " AND p.status='active'"
    rows = ke_db.psql_csv(
        "SELECT o.%s AS object_id, p.kb_id AS kb_id "
        "  FROM %s o "
        "  LEFT JOIN analytics.kb_projection p "
        "         ON p.object_type=%s AND p.object_id = o.%s%s "
        " WHERE o.%s=%s OR o.%s=%s OR ('analytics/%s/' || o.%s)=%s"
        % (id_col, table, _q(typ), id_col, status_clause,
           id_col, _q(val), code_col, _q(val), typ, code_col, _q(val)))
    object_ids: list[str] = []
    kb_ids: list[str] = []
    for row in rows:
        oid = _s(row.get("object_id")).strip()
        if oid and oid not in object_ids:
            object_ids.append(oid)
        kb = _s(row.get("kb_id")).strip()
        if kb and kb not in kb_ids:
            kb_ids.append(kb)
    if len(object_ids) > 1:
        return {"object_id": "", "kb_ids": [], "ambiguous": True}
    return {"object_id": object_ids[0] if object_ids else "",
            "kb_ids": sorted(kb_ids), "ambiguous": False}


def kb_ids_for_object(object_type: str, object_id: str,
                      include_inactive: bool = False) -> list[str]:
    """按对象查它投影到的 KB IDs（fact / dimension；接受 ID / code / 旧 slug）。

    `scenario` 没有多 KB 关系：传进来直接返回 []（不要指望自动 fanout）。
    """
    typ = (object_type or "").strip().lower()
    if typ not in KB_OBJECT_TYPES:
        return []
    return list(_projection_lookup(typ, object_id, include_inactive)["kb_ids"])


def list_kb_objects(kb_id: str) -> dict:
    """列出一个 KB 投影的 fact / dimension（核对用；scenario 不在此表）。"""
    kb = _s(kb_id).strip()
    out = {"kb_id": kb, "fact": [], "dimension": [], "count": 0}
    if not kb:
        return out
    rows = ke_db.psql_csv(
        "SELECT p.object_type AS object_type, p.object_id AS object_id, "
        "       coalesce(f.code, d.code) AS object_code, "
        "       coalesce(f.name, d.name) AS object_name, p.source AS source "
        "  FROM analytics.kb_projection p "
        "  LEFT JOIN analytics.fact f "
        "         ON p.object_type='fact' AND f.fact_id=p.object_id "
        "  LEFT JOIN analytics.dimension d "
        "         ON p.object_type='dimension' AND d.dimension_id=p.object_id "
        " WHERE p.kb_id=%s AND p.status='active' "
        " ORDER BY p.object_type, object_code" % _q(kb))
    for row in rows:
        kind = _s(row.get("object_type"))
        if kind in ("fact", "dimension"):
            out[kind].append(row)
    out["count"] = len(out["fact"]) + len(out["dimension"])
    return out


def _kb_projection_sql(rows: list[tuple], status: str = "active",
                       source: str = "manual") -> str:
    """关系 upsert 脚本：幂等（ON CONFLICT 更新状态/来源），rows=(kb, type, id)。"""
    values = ",\n    ".join(
        "(%s, %s, %s, %s, %s)" % (_q(_s(kb)), _q(_s(kind)), _q(_s(oid)),
                                   _q(status), _q(source))
        for kb, kind, oid in rows if _s(kb) and _s(oid))
    return ("INSERT INTO analytics.kb_projection "
            "(kb_id, object_type, object_id, status, source)\nVALUES\n    %s\n"
            "ON CONFLICT (kb_id, object_type, object_id) DO UPDATE SET\n"
            "    status = EXCLUDED.status,\n"
            "    source = EXCLUDED.source,\n"
            "    updated_at = now();\n" % values)


def upsert_kb_projection(object_type: str, object_id: str, kb_ids: Any = None,
                         status: str = "active", source: str = "manual",
                         dry_run: bool = True) -> dict:
    """登记 fact / dimension → KB 的投影关系（幂等；默认 dry_run 只回执 SQL）。

    `kb_ids` 可传单个 KB 或列表；关系表是 fact/dimension 多 KB fanout 的唯一真源。
    scenario 不登记（只写显式目标 KB），传进来直接报 `invalid_object_type`。
    """
    typ = (object_type or "").strip().lower()
    stat = (status or "active").strip().lower()
    src = (source or "manual").strip().lower()
    out = {"ok": False, "object_type": typ, "object_id": _s(object_id),
           "kb_ids": [], "status": stat, "source": src,
           "dry_run": bool(dry_run), "applied": False}
    if typ not in KB_OBJECT_TYPES:
        return dict(out, error="invalid_object_type",
                    hint="只登记 fact / dimension；scenario 只写显式目标 KB")
    if stat not in KB_PROJECTION_STATUSES:
        return dict(out, error="invalid_status", hint="status=active|inactive")
    if src not in KB_PROJECTION_SOURCES:
        return dict(out, error="invalid_source", hint="source=manual|backfill|sync")
    wanted = [kb_ids] if isinstance(kb_ids, str) else list(kb_ids or [])
    targets: list[str] = []
    for raw in wanted:
        kb = _s(raw).strip()
        if kb and kb not in targets:
            targets.append(kb)
    if not targets:
        return dict(out, error="kb_ids_required", hint="至少给一个 kb_id")
    try:
        obj = _resolve_kb_object(typ, object_id)
    except ValueError as exc:
        return dict(out, error=str(exc).split(":", 1)[0], detail=str(exc)[:300],
                    hint="object_id 用 fact_id/dimension_id（code / 旧 slug 也接受）")
    sql = _kb_projection_sql([(kb, typ, obj["object_id"]) for kb in targets],
                             stat, src)
    out.update({"object_id": obj["object_id"],
                "object_code": _s(obj.get("object_code")),
                "kb_ids": targets, "sql": sql})
    if dry_run:
        return dict(out, ok=True)
    ke_db.psql(sql, stdin=True)
    return dict(out, ok=True, applied=True)


def _all_projection_kbs() -> list[str]:
    rows = ke_db.psql_csv(
        "SELECT DISTINCT kb_id FROM analytics.kb_projection "
        " WHERE status='active' ORDER BY 1")
    return [_s(r.get("kb_id")) for r in rows if _s(r.get("kb_id"))]


def _projection_targets(objects: dict, explicit_kb: str = "",
                        register: bool = True) -> dict:
    """算出每个对象要同步到哪些 KB（scenario 只认显式 KB）。

    返回 `{targets: {kb_id: {kind: [ids]}}, warnings, registrations}`；
    `registrations` 是本次要顺带登记的 (kb, kind, object_id)，只在真实写入时执行。
    """
    targets: dict[str, dict[str, list]] = {}
    warnings: list[dict] = []
    registrations: list[tuple] = []

    def add(kb: str, kind: str, object_id: str) -> None:
        bucket = targets.setdefault(kb, {}).setdefault(kind, [])
        if object_id not in bucket:
            bucket.append(object_id)

    explicit = _s(explicit_kb).strip()
    for kind in KB_OBJECT_TYPES:
        for raw in objects.get(kind) or []:
            oid = _s(raw).strip()
            if not oid:
                continue
            found = {"object_id": "", "kb_ids": [], "ambiguous": False}
            try:
                found = _projection_lookup(kind, oid)
            except Exception as exc:  # noqa: BLE001 迁移未执行/库不可达 → 退回旧行为
                warnings.append({"kind": kind, "id": oid, "ok": False,
                                 "warning": True,
                                 "error": "projection_lookup_failed",
                                 "detail": str(exc)[:200]})
            if found.get("ambiguous"):
                warnings.append({"kind": kind, "id": oid, "ok": False,
                                 "warning": True, "error": "ambiguous_object",
                                 "hint": "ID 与 code 命中不同对象；请传 canonical ID"})
                continue
            kbs = list(found.get("kb_ids") or [])
            canonical = _s(found.get("object_id")) or oid
            if explicit and explicit not in kbs:
                kbs.append(explicit)
                if register:
                    registrations.append((explicit, kind, canonical))
            if not kbs:
                warnings.append({"kind": kind, "id": oid, "ok": False,
                                 "warning": True, "error": "no_projection",
                                 "hint": "先 upsert_kb_projection 登记 KB，或显式传 kb_id"})
                continue
            for kb in kbs:
                add(kb, kind, canonical)

    scenario_ids = [_s(x).strip() for x in objects.get("scenario") or []
                    if _s(x).strip()]
    if scenario_ids:
        if explicit:
            for sid in scenario_ids:
                add(explicit, "scenario", sid)
        else:
            for sid in scenario_ids:
                warnings.append({"kind": "scenario", "id": sid, "ok": False,
                                 "warning": True,
                                 "error": "scenario_requires_explicit_kb",
                                 "hint": "场景不进入多 KB 自动投影；必须显式传 kb_id"})

    if "service" in objects:
        wanted = [_s(x).strip() for x in objects.get("service") or []
                  if _s(x).strip()]
        if targets:
            service_kbs = list(targets)
        elif explicit:
            service_kbs = [explicit]
        else:
            try:
                service_kbs = _all_projection_kbs()
            except Exception as exc:  # noqa: BLE001
                service_kbs = []
                warnings.append({"kind": "service", "id": "", "ok": False,
                                 "warning": True,
                                 "error": "projection_lookup_failed",
                                 "detail": str(exc)[:200]})
            if not service_kbs:
                warnings.append({"kind": "service", "id": "", "ok": False,
                                 "warning": True, "error": "no_projection",
                                 "hint": "没有任何 KB 投影关系；先登记或显式传 kb_id"})
        for kb in service_kbs:
            if wanted:
                for sid in wanted:
                    add(kb, "service", sid)
            else:
                add(kb, "service", "")  # 空串 = 该库全部 active 服务

    return {"targets": targets, "warnings": warnings,
            "registrations": registrations}


# ---------------------------------------------------------------------------
# 页面同步（幂等；只写 Fact / Dimension / StandardQueryScenario）
# ---------------------------------------------------------------------------
def _write_page(kb_id: str, page: dict) -> dict:
    """统一走 ke_pages.write_knowledge：PG 正文与图节点 articleBody 同源。"""
    import ke_pages  # noqa: PLC0415
    return ke_pages.write_knowledge(
        kb_id, page, strict_source=True, sync_folders=False, skip_graph=False)


def _service_slug(service_name: str) -> str:
    # 与本体页 slug 规则一致：<类型所属模块>/<类小写>/<名称>
    return "agent/mcpservice/%s" % _s(service_name)


def _service_page(row: dict) -> dict:
    name = _s(row.get("service_name"))
    db_type = _s(row.get("database_type"))
    lines = [
        "# MCP 服务：%s" % name, "",
        "## 自助取数映射接口", "",
        "- mapping_service_id: `%s`" % _s(row.get("service_id")),
        "- database_type: `%s`（%s）" % (db_type, DB_TYPE_LABELS.get(db_type, db_type)),
        "- platform_mcp_service_id: `%s`" % _s(row.get("platform_service_id") or "—"),
        "- 作用域：%s" % _s(row.get("scope") or "—"),
        "- 能力：%s" % _s(row.get("capabilities") or "—"),
        "- 说明：%s" % _s(row.get("description") or "—"), "",
        "## 使用该服务的对象", "",
    ]
    objects = row.get("objects") or []
    if objects:
        lines += _table(["类型", "对象", "绑定类型"], [
            [o.get("object_type"), o.get("object_name") or o.get("object_id"),
             o.get("binding_type")]
            for o in objects])
    else:
        lines.append("（无）")
    lines += ["", PUBLIC_PROMPT]
    return {
        "slug": _service_slug(name),
        "title": "MCP 服务：%s" % name,
        "page_type": "agent:MCPService",
        "mode": "document",
        "wiki_content": "\n".join(lines).rstrip() + "\n",
        "summary": ("MCP 服务 %s（%s）" % (name, db_type))[:200],
        "attributes": dict(
            {"analytics:databaseType": db_type,
             "analytics:mappingServiceId": _s(row.get("service_id")),
             "skos:definition": _s(row.get("description") or "")},
            **({"analytics:platformMcpServiceId": _s(row["platform_service_id"])}
               if row.get("platform_service_id") else {})),
        "source": {"source_text": "analytics mcp service projection"},
    }


def list_active_services() -> list[dict]:
    rows = ke_db.psql_csv(
        "SELECT s.service_id, s.service_name, s.database_type, s.scope, "
        "       s.capabilities, s.description, "
        "       (SELECT ms.id FROM mcp_services ms WHERE ms.name=s.service_name "
        "         AND ms.deleted_at IS NULL ORDER BY ms.created_at DESC LIMIT 1) "
        "         AS platform_service_id, "
        "       coalesce((SELECT jsonb_agg(jsonb_build_object("
        "           'object_type', b.object_type, 'object_id', b.object_id, "
        "           'binding_type', b.binding_type, 'object_name', "
        "           CASE b.object_type WHEN 'fact' THEN f.name "
        "                WHEN 'dimension' THEN d.name ELSE b.object_id END) "
        "           ORDER BY b.object_type, b.object_id) "
        "         FROM analytics.binding b "
        "         LEFT JOIN analytics.fact f ON b.object_type='fact' AND f.fact_id=b.object_id "
        "         LEFT JOIN analytics.dimension d ON b.object_type='dimension' AND d.dimension_id=b.object_id "
        "        WHERE b.service_id=s.service_id AND b.status='active'), '[]'::jsonb) AS objects "
        "  FROM analytics.mcp_service s WHERE s.status='active' ORDER BY s.service_name")
    for row in rows:
        row["objects"] = _json(row.get("objects"), [])
    return rows


def _semantic_edges() -> list[tuple]:
    """从配置重建全量语义边（事实维度 + 场景来源/服务 + 对象服务）。"""
    rows = ke_db.psql_csv(
        "SELECT fact_code, dimension_code FROM analytics.v_fact_dimension_path "
        "WHERE status='active'")
    edges = [("analytics/fact/%s" % r["fact_code"],
              "analytics:factUsesDimension",
              "analytics/dimension/%s" % r["dimension_code"]) for r in rows]
    scenario_facts = ke_db.psql_csv(
        "SELECT scenario_id, fact_code FROM analytics.v_scenario_fact "
        "WHERE status='active'")
    for r in scenario_facts:
        edges.append(("analytics/scenario/%s" % r["scenario_id"],
                      "analytics:scenarioBasedOnFact",
                      "analytics/fact/%s" % r["fact_code"]))
    scenario_services = ke_db.psql_csv(
        "SELECT s.scenario_id, m.service_name FROM analytics.scenario s "
        "JOIN analytics.mcp_service m ON m.service_id=s.service_id "
        "WHERE s.status='active' AND m.status='active'")
    for r in scenario_services:
        edges.append(("analytics/scenario/%s" % r["scenario_id"],
                      "analytics:scenarioUsesMcpService",
                      _service_slug(r["service_name"])))
    try:
        relation_rows = ke_db.psql_csv(
            "SELECT from_fact_code, to_fact_code FROM analytics.v_fact_relation "
            " WHERE status='active'")
        for r in relation_rows:
            edges.append(("analytics/fact/%s" % r["from_fact_code"],
                          "analytics:factRelation",
                          "analytics/fact/%s" % r["to_fact_code"]))
    except Exception:  # noqa: BLE001
        pass
    edges.extend(_binding_service_edges())
    return edges


def _binding_service_edges() -> list[tuple]:
    rows = ke_db.psql_csv(
        "SELECT b.object_type, "
        "       CASE b.object_type WHEN 'fact' THEN f.code "
        "            WHEN 'dimension' THEN d.code ELSE b.object_id END AS object_code, "
        "       s.service_name "
        "  FROM analytics.binding b "
        "  JOIN analytics.mcp_service s ON s.service_id=b.service_id AND s.status='active' "
        "  LEFT JOIN analytics.fact f ON b.object_type='fact' AND f.fact_id=b.object_id "
        "  LEFT JOIN analytics.dimension d ON b.object_type='dimension' AND d.dimension_id=b.object_id "
        " WHERE b.status='active' AND b.object_type IN ('fact','dimension')")
    out = []
    for row in rows:
        prefix = "analytics/fact" if row["object_type"] == "fact" else "analytics/dimension"
        out.append(("%s/%s" % (prefix, row["object_code"]),
                    "analytics:objectUsesMcpService",
                    _service_slug(row["service_name"])))
    return out


def _kb_analytics_slugs(kb_id: str) -> set[str]:
    """该 KB 里已存在的 analytics 页 + MCP 服务页 slug（图边只认落地的页）。"""
    rows = ke_db.psql_csv(
        "SELECT DISTINCT slug FROM wiki_pages WHERE knowledge_base_id=%s "
        "AND deleted_at IS NULL "
        "AND (slug LIKE 'analytics/%%' OR slug LIKE 'agent/mcpservice/%%')"
        % _q(kb_id))
    return {_s(r.get("slug")) for r in rows if _s(r.get("slug"))}


def _semantic_edges_for_kb(kb_id: str) -> list[tuple]:
    """按 KB 过滤语义边：两端页面必须都在这个 KB。

    为什么过滤：语义边是跨库全量配置，直接写进单个 KB 会产生大量
    `目标页不存在`；按页面落地情况过滤后，多 KB fanout 各建各的边。
    读不到页面索引时退回旧行为（全量边，由 add_edges_batch 逐条报错）。
    """
    edges = _semantic_edges()
    if not edges:
        return []
    try:
        slugs = _kb_analytics_slugs(kb_id)
    except Exception:  # noqa: BLE001
        return edges
    if not slugs:
        return []
    return [e for e in edges if e[0] in slugs and e[2] in slugs]


def _delete_analytics_edges(kb_id: str) -> None:
    """重建前先删本库 analytics 对象的旧出边（维度减少/关系删除后不残留）。"""
    import ke_neo4j  # noqa: PLC0415
    for rel in ANALYTICS_REL_TYPES:
        ke_neo4j.query(
            "MATCH (a:BodhiInstance {kb_id:$kb})-[r:`%s`]->() "
            "WHERE a.slug STARTS WITH 'analytics/' DELETE r" % rel,
            {"kb": kb_id})


def _sync_kb(kb_id: str, kind_map: dict, dry_run: bool,
             sync_folders: bool, services: list[dict] | None = None) -> dict:
    """把一批对象投影到单个 KB（页面 + 文件夹 + 图边），返回该 KB 的回执。"""
    import ke_pages  # noqa: PLC0415
    results: list[dict] = []
    specs: list[tuple] = []
    loaders = {"fact": fact_spec, "dimension": dimension_spec,
               "scenario": scenario_spec}
    for kind in ("fact", "dimension", "scenario"):
        for raw in kind_map.get(kind) or []:
            oid = _s(raw).strip()
            if not oid:
                continue
            try:
                page = _page_of(kind, loaders[kind](oid))
                specs.append((kind, oid, page))
            except Exception as exc:  # noqa: BLE001  单页失败不打断整批
                results.append({"kind": kind, "id": oid, "kb_id": kb_id,
                                "ok": False, "error": str(exc)[:400]})
    if "service" in kind_map:
        wanted = {_s(x).strip() for x in kind_map.get("service") or []
                  if _s(x).strip()}
        rows = list_active_services() if services is None else services
        for row in rows:
            sid = _s(row.get("service_id"))
            if wanted and sid not in wanted:
                continue
            specs.append(("service", sid, _service_page(row)))
    if dry_run:
        for kind, oid, page in specs:
            results.append({"kind": kind, "id": oid, "kb_id": kb_id,
                            "slug": page["slug"], "ok": True,
                            "receipt": {"dry_run": True}})
        return {"kb_id": kb_id, "specs": len(specs), "written": 0,
                "results": results, "edges": {}}
    written = 0
    batch: dict = {}
    if specs:
        try:
            batch = ke_pages.write_knowledge_batch(
                kb_id, [page for _, _, page in specs],
                strict_source=True, sync_folders=False)
        except Exception as exc:  # noqa: BLE001
            results.append({"kind": "batch_write", "kb_id": kb_id, "ok": False,
                            "error": str(exc)[:400]})
        receipts = {str(r.get("slug")): r for r in batch.get("pages") or []}
        for kind, oid, page in specs:
            receipt = receipts.get(str(page.get("slug")))
            if receipt:
                results.append({"kind": kind, "id": oid, "kb_id": kb_id,
                                "slug": page["slug"], "ok": True,
                                "receipt": receipt})
                written += 1
            else:
                results.append({"kind": kind, "id": oid, "kb_id": kb_id,
                                "slug": page["slug"], "ok": False,
                                "error": "knowledge_save 未返回该页"})
        for err in batch.get("errors") or []:
            results.append({"kind": "batch_error", "kb_id": kb_id, "ok": False,
                            "error": str(err)[:400]})
    if specs and sync_folders:
        try:
            ke_pages.sync_folders(kb_id)
        except Exception as exc:  # noqa: BLE001
            results.append({"kind": "folders", "kb_id": kb_id, "ok": False,
                            "error": str(exc)[:400]})
    edges: list[tuple] = []
    edge_ready = False
    if specs:
        try:
            edges = _semantic_edges_for_kb(kb_id)
            edge_ready = True
        except Exception as exc:  # noqa: BLE001  建边失败不删旧边
            results.append({"kind": "edge_build", "kb_id": kb_id, "ok": False,
                            "error": str(exc)[:400]})
    edge_out: dict = {}
    if edge_ready:
        try:
            _delete_analytics_edges(kb_id)
        except Exception as exc:  # noqa: BLE001
            results.append({"kind": "edge_cleanup", "kb_id": kb_id, "ok": False,
                            "error": str(exc)[:400]})
        if edges:
            try:
                import ke_graph  # noqa: PLC0415
                edge_out = ke_graph.add_edges_batch(kb_id, edges)
                results.append({"kind": "edges", "kb_id": kb_id, "ok": True,
                                "edges": edge_out})
            except Exception as exc:  # noqa: BLE001
                results.append({"kind": "edges", "kb_id": kb_id, "ok": False,
                                "error": str(exc)[:400]})
    return {"kb_id": kb_id, "specs": len(specs), "written": written,
            "results": results, "edges": edge_out}


def _page_of(kind: str, spec: dict) -> dict:
    """把配置规格转成 ke_pages.write_knowledge 的 spec（不写映射页）。"""
    code = _s(spec.get("code") or spec.get("scenario_id") or spec.get("fact_id")
              or spec.get("dimension_id"))
    if kind == "fact":
        slug = "analytics/fact/%s" % code
        title = "事实：%s" % _s(spec.get("name") or code)
        page_type = "analytics:Fact"
        content = render_fact_page(spec)
        attrs = {"analytics:grain": _s(spec.get("grain")),
                 "analytics:mappingObjectType": _s(spec.get("mapping_object_type") or "fact"),
                 "analytics:mappingObjectId": _s(spec.get("mapping_object_id") or spec.get("fact_id"))}
    elif kind == "dimension":
        slug = "analytics/dimension/%s" % code
        title = "维度：%s" % _s(spec.get("name") or code)
        page_type = "analytics:Dimension"
        content = render_dimension_page(spec)
        attrs = {"analytics:mappingObjectType": _s(spec.get("mapping_object_type") or "dimension"),
                 "analytics:mappingObjectId": _s(spec.get("mapping_object_id") or spec.get("dimension_id"))}
    elif kind == "scenario":
        slug = "analytics/scenario/%s" % code
        title = "标准取数场景：%s" % _s(spec.get("name") or code)
        page_type = "analytics:StandardQueryScenario"
        content = ""
        attrs = {
            "analytics:sqlStatement": _s(spec.get("source_sql")),
            "analytics:sqlSemantics": (
                json.dumps(spec.get("sql_semantics") or {}, ensure_ascii=False, indent=2)
                if spec.get("sql_semantics") else ""),
            "skos:note": render_scenario_note(spec),
        }
    else:
        raise ValueError("kind 只能是 fact / dimension / scenario")
    if spec.get("description"):
        attrs["skos:definition"] = _s(spec["description"])
    page_mode = "entity" if kind == "scenario" else "document"
    return {"slug": slug, "title": title, "page_type": page_type, "mode": page_mode,
            "wiki_content": content, "summary": _s(spec.get("description"))[:200],
            "attributes": attrs,
            "source": {"source_text": "analytics config projection"}}


def sync_pages(kb_id: str, kind: str = "all", ids: list[str] | None = None,
               dry_run: bool = True, skip_graph: bool = False,
               batch: bool = True) -> dict:
    """把配置表投影成 wiki 页（幂等）。返回逐页回执，不抛单页失败。

    默认走 `sync_pages_affected` → `ke_pages.write_knowledge_batch`，与
    bodhi-mcp 的 knowledge_save 共用同一个写入内核；`batch=False` 仅保留旧的
    单页兼容路径。

    `batch=True` 时 fact/dimension 会按 `analytics.kb_projection` fanout 到所有
    关系 KB（`kb_id` 仍作为显式目标 + 首次登记），scenario 只写 `kb_id`。
    """
    if not kb_id:
        raise ValueError("sync_pages 需要 kb_id")
    if batch:
        if kind == "all":
            objects = {k: list_ids(k) for k in ("fact", "dimension", "scenario")}
            objects["service"] = []
        elif kind in ("fact", "dimension", "scenario"):
            objects = {kind: ids or list_ids(kind)}
        elif kind == "service":
            objects = {"service": ids or []}
        else:
            raise ValueError("kind 只能是 all / fact / dimension / scenario / service")
        out = sync_pages_affected(kb_id, objects, dry_run=dry_run,
                                  sync_folders=True)
        if not dry_run and kind == "all":
            # 保留旧同步的全量清理语义：删除 dim_tool 旧页和旧 mcpservice 目录页。
            try:
                import ke_pages  # noqa: PLC0415
                old = ke_db.psql_csv(
                    "SELECT slug FROM wiki_pages WHERE knowledge_base_id=%s "
                    "AND deleted_at IS NULL AND slug LIKE 'analytics/mcpservice/%%'"
                    % _q(kb_id))
                old_slugs = ["analytics/dimension/tool"] + [r["slug"] for r in old]
                deleted = ke_pages.delete_pages(kb_id, old_slugs, sync_folders=False)
                out.setdefault("results", []).append(
                    {"kind": "cleanup", "id": "dim_tool_old_service",
                     "ok": True, "receipt": deleted})
                out["count"] = len(out["results"])
            except Exception as exc:  # noqa: BLE001
                out.setdefault("results", []).append(
                    {"kind": "cleanup", "id": "dim_tool_old_service",
                     "ok": False, "error": str(exc)[:400]})
                out["count"] = len(out["results"])
        return out
    import ke_pages  # noqa: PLC0415  懒导入：纯渲染测试不需要页面依赖
    kinds = (["fact", "dimension", "scenario", "service"] if kind == "all"
             else [kind])
    results: list[dict] = []
    edges: list[tuple] = []
    ok = 0
    if not dry_run:
        # 用户 2026-11-22 确认：dim_tool 冗余维度硬删除（PG 页 + 图节点/边）
        try:
            old = ke_db.psql_csv(
                "SELECT slug FROM wiki_pages WHERE knowledge_base_id=%s "
                "AND deleted_at IS NULL AND slug LIKE 'analytics/mcpservice/%%'"
                % _q(kb_id))
            old_slugs = ["analytics/dimension/tool"] + [r["slug"] for r in old]
            deleted = ke_pages.delete_pages(
                kb_id, old_slugs, sync_folders=False)
            results.append({"kind": "cleanup", "id": "dim_tool_old_service",
                            "ok": True, "receipt": deleted})
        except Exception as exc:  # noqa: BLE001
            results.append({"kind": "cleanup", "id": "dim_tool_old_service",
                            "ok": False, "error": str(exc)[:400]})
    for k in kinds:
        if k == "service":
            continue
        target_ids = ids if (ids and kind != "all") else list_ids(k)
        for object_id in target_ids:
            try:
                spec = {"fact": fact_spec, "dimension": dimension_spec,
                        "scenario": scenario_spec}[k](object_id)
                page = _page_of(k, spec)
                if dry_run:
                    receipt = {"dry_run": True, "slug": page["slug"]}
                else:
                    receipt = _write_page(kb_id, page)
                    if not (receipt.get("ok") or receipt.get("applied")):
                        raise RuntimeError(receipt.get("error") or receipt.get("hint")
                                           or "write_knowledge 未写入")
                results.append({"kind": k, "id": object_id,
                                "slug": page["slug"], "ok": True, "receipt": receipt})
                if not dry_run:
                    ok += 1
                    if k == "fact":
                        for d in spec.get("dimensions") or []:
                            code = _s(d.get("dimension_code"))
                            if code:
                                edges.append((page["slug"], "analytics:factUsesDimension",
                                              "analytics/dimension/%s" % code))
            except Exception as exc:  # noqa: BLE001  单页失败不打断整批
                results.append({"kind": k, "id": object_id, "ok": False,
                                "error": str(exc)[:400]})
    if "service" in kinds:
        for row in list_active_services():
            try:
                page = _service_page(row)
                if dry_run:
                    receipt = {"dry_run": True, "slug": page["slug"]}
                else:
                    receipt = _write_page(kb_id, page)
                    if not (receipt.get("ok") or receipt.get("applied")):
                        raise RuntimeError(receipt.get("error") or receipt.get("hint")
                                           or "write_knowledge 未写入")
                    ok += 1
                results.append({"kind": "service", "id": row.get("service_id"),
                                "slug": page["slug"], "ok": True, "receipt": receipt})
            except Exception as exc:  # noqa: BLE001
                results.append({"kind": "service", "id": row.get("service_id"),
                                "ok": False, "error": str(exc)[:400]})
    if not dry_run:
        # 无论本次同步哪一类页面，都按配置重建全量语义边，避免局部同步清空其它边
        try:
            edges = _semantic_edges_for_kb(kb_id)
        except Exception as exc:  # noqa: BLE001
            edges = []  # 建边失败就不要删旧边（半套边比旧边更糟）
            results.append({"kind": "edge_build", "ok": False,
                            "error": str(exc)[:400]})
    if not dry_run and results:
        try:
            ke_pages.sync_folders(kb_id)
        except Exception as exc:  # noqa: BLE001
            results.append({"kind": "folders", "ok": False, "error": str(exc)[:400]})
    edge_out = {}
    if not dry_run and (edges or ok):
        try:
            # 语义关系重建：先删本库 analytics 对象的旧出边，避免维度减少后残留
            _delete_analytics_edges(kb_id)
        except Exception as exc:  # noqa: BLE001
            results.append({"kind": "edge_cleanup", "ok": False,
                            "error": str(exc)[:400]})
        if edges:
            try:
                import ke_graph  # noqa: PLC0415
                edge_out = ke_graph.add_edges_batch(kb_id, edges)
                results.append({"kind": "edges", "ok": True, "edges": edge_out})
            except Exception as exc:  # noqa: BLE001
                results.append({"kind": "edges", "ok": False, "error": str(exc)[:400]})
    return {"kb_id": kb_id, "kind": kind, "dry_run": bool(dry_run),
            "count": len(results), "written": ok, "edges": edge_out,
            "results": results}



def sync_pages_affected(kb_id: str = "", objects: dict | None = None,
                        dry_run: bool = True, sync_folders: bool = True,
                        register: bool = True) -> dict:
    """只投影受影响对象；fact/dimension 按 KB 投影关系自动 fanout。

    * `kb_id` 仍可显式给（旧调用完全兼容）：scenario 只写这个 KB；
    * `kb_id` 省略时按 `analytics.kb_projection` 找 fact/dimension 的目标 KB；
    * service 页/图边跟随本次每个 KB 一起同步；
    * 返回按 KB 汇总，`results[]` 每项带 `kb_id`。
    """
    objects = objects or {}
    explicit = _s(kb_id).strip()
    if not any(objects.get(k) for k in ("fact", "dimension", "scenario")) \
            and "service" not in objects:
        return {"kb_id": explicit, "kind": "affected", "dry_run": bool(dry_run),
                "count": 0, "written": 0, "edges": {}, "kb_ids": [],
                "warnings": [], "registered": [], "results": [],
                "hint": "没有需要同步的对象"}
    plan = _projection_targets(objects, explicit, register=register)
    targets = plan["targets"]
    # 规划告警（无关系/歧义/迁移未执行）只放 warnings，不混进 pages results
    results: list[dict] = []
    registered: list[dict] = []
    pending = [row for row in plan["registrations"] if _s(row[2]).strip()]
    if pending and not dry_run:
        try:
            ke_db.psql(_kb_projection_sql(pending, "active", "sync"), stdin=True)
            registered = [{"kb_id": kb, "kind": kind, "id": oid}
                          for kb, kind, oid in pending]
        except Exception as exc:  # noqa: BLE001  登记失败不阻断页面同步
            results.append({"kind": "projection", "id": "", "ok": False,
                            "warning": True, "error": "register_failed",
                            "detail": str(exc)[:300]})
    elif pending:
        registered = [{"kb_id": kb, "kind": kind, "id": oid, "dry_run": True}
                      for kb, kind, oid in pending]
    services: list[dict] | None = None
    per_kb: list[dict] = []
    written = 0
    for kb, kind_map in targets.items():
        if "service" in kind_map and services is None:
            try:
                services = list_active_services()
            except Exception as exc:  # noqa: BLE001
                services = []
                results.append({"kind": "service", "kb_id": kb, "ok": False,
                                "error": str(exc)[:400]})
        one = _sync_kb(kb, kind_map, dry_run, sync_folders, services)
        per_kb.append(one)
        results.extend(one["results"])
        written += one["written"]
    edges_by_kb = {one["kb_id"]: one["edges"] for one in per_kb
                   if one.get("edges")}
    if len(per_kb) == 1:
        edge_out = per_kb[0].get("edges") or {}
    elif per_kb:
        edge_out = {"ok": True, "by_kb": edges_by_kb,
                    "written": sum(int((v or {}).get("written") or 0)
                                   for v in edges_by_kb.values())}
    else:
        edge_out = {}
    out = {"kb_id": explicit, "kind": "affected", "dry_run": bool(dry_run),
           "count": len(results), "written": written, "edges": edge_out,
           "kb_ids": sorted(targets), "warnings": plan["warnings"],
           "skipped": len(plan["warnings"]),
           "registered": registered,
           "per_kb": [{"kb_id": one["kb_id"], "specs": one["specs"],
                       "written": one["written"]} for one in per_kb],
           "results": results}
    if not explicit and len(targets) > 1:
        out["hint"] = ("已按 analytics.kb_projection 自动 fanout 到 %d 个知识库"
                       % len(targets))
    return out


def sync_projection(kb_id: str = "", kind: str = "all",
                    ids: list[str] | None = None, objects: dict | None = None,
                    dry_run: bool = True, sync_folders: bool = True,
                    register: bool = True) -> dict:
    """自动 fanout 入口：不用逐个手填 kb_id。

    * fact / dimension 按 `analytics.kb_projection` 找目标 KB（没有关系就跳过）；
    * scenario 仍需 `kb_id`：只在显式目标 KB 同步（不进入多 KB 自动投影）；
    * `kind=all` 且没给 `kb_id` 时跳过 scenario，只同步 fact/dimension/service。
    """
    explicit = _s(kb_id).strip()
    if objects is None:
        if kind == "all":
            objects = {k: list_ids(k) for k in KB_OBJECT_TYPES}
            objects["service"] = []
            if explicit:
                objects["scenario"] = list_ids("scenario")
        elif kind in KB_OBJECT_TYPES:
            objects = {kind: ids or list_ids(kind)}
        elif kind == "scenario":
            objects = {"scenario": ids or list_ids("scenario")}
        elif kind == "service":
            objects = {"service": ids or []}
        else:
            raise ValueError("kind 只能是 all / fact / dimension / scenario / service")
    out = sync_pages_affected(explicit, objects, dry_run=dry_run,
                              sync_folders=sync_folders, register=register)
    out["entry"] = "sync_projection"
    return out


def _resolve_mapping_object(object_type: str, object_id: str) -> tuple[dict, str]:
    """解析 canonical / code / 标题 / 旧 slug 到内部对象；返回 (row, input_form)。"""
    typ = (object_type or "").strip().lower()
    val = (object_id or "").strip()
    if typ not in ("fact", "dimension") or not val:
        return {}, ""
    table, id_col, code_col = {
        "fact": ("analytics.fact", "fact_id", "code"),
        "dimension": ("analytics.dimension", "dimension_id", "code"),
    }[typ]
    rows = ke_db.psql_csv(
        "SELECT %s AS object_id, %s AS object_code, name FROM %s "
        "WHERE %s=%s OR %s=%s OR name=%s OR ('analytics/%s/' || %s)=%s "
        "ORDER BY CASE WHEN %s=%s THEN 0 ELSE 1 END LIMIT 2"
        % (id_col, code_col, table, id_col, _q(val), code_col, _q(val), _q(val),
           typ, code_col, _q(val), id_col, _q(val)))
    if not rows:
        return {}, ""
    if len(rows) > 1:
        # 同名对象不自动选，避免歧义
        return {}, "ambiguous"
    return rows[0], "resolved" if rows[0]["object_id"] != val else "canonical"


def mapping_lookup(mapping_object_type: str = "", mapping_object_id: str = "",
                   mapping_service_id: str = "") -> dict:
    """按知识页映射接口查物理映射（只读；知识页不承载物理表/列）。

    正式且唯一参数：mapping_object_type / mapping_object_id / mapping_service_id。
    旧参数 object_type / object_id / fact_id / dimension_id / canonical_id 不再接受。
    """
    typ = (mapping_object_type or "").strip().lower()
    oid = (mapping_object_id or "").strip()
    sid = (mapping_service_id or "").strip()
    if typ not in ("fact", "dimension") or not oid:
        return {"ok": False, "status": "invalid_argument",
                "mapping_object_type": typ, "mapping_object_id": oid,
                "mapping_service_id": sid or None, "bindings": [], "levels": [],
                "error": "invalid_argument",
                "hint": ("必须使用 mapping_object_type=fact|dimension，"
                         "mapping_object_id=fact_id/dimension_id；不要传 slug、标题或 object_id")}
    obj, how = _resolve_mapping_object(typ, oid)
    if not obj:
        return {"ok": False, "status": "missing", "mapping_object_type": typ,
                "mapping_object_id": oid, "mapping_service_id": sid or None,
                "bindings": [], "levels": [], "error": "unknown_mapping_object",
                "hint": ("对象不存在或有同名歧义；请从知识页复制 "
                         "mapping_object_type / mapping_object_id，不要用 slug 或标题")}
    resolved = str(obj["object_id"])
    where = ("WHERE b.object_type=%s AND b.object_id=%s AND b.status='active'"
             % (_q(typ), _q(resolved)))
    if sid:
        where += " AND b.service_id=%s" % _q(sid)
    rows = ke_db.psql_csv(
        "SELECT b.binding_id, b.object_type, b.object_id, b.service_id, "
        "       b.binding_type, b.tool_name, s.service_name, s.database_type, "
        "       s.status AS service_status, "
        "       COALESCE((SELECT jsonb_agg(to_jsonb(m) ORDER BY m.sort_order, m.mapping_id) "
        "                   FROM analytics.field_mapping m "
        "                  WHERE m.binding_id=b.binding_id AND m.status='active'), '[]'::jsonb) "
        "         AS field_mappings, "
        "       COALESCE((SELECT jsonb_agg(to_jsonb(e) ORDER BY e.semantic_id, e.semantic_value) "
        "                   FROM analytics.enum_mapping e "
        "                  WHERE e.binding_id=b.binding_id AND e.status='active'), '[]'::jsonb) "
        "         AS enum_mappings "
        "  FROM analytics.binding b "
        "  LEFT JOIN analytics.mcp_service s ON s.service_id=b.service_id "
        + where + " ORDER BY b.service_id, b.binding_id")
    db_type = next((r.get("database_type") for r in rows
                    if r.get("service_status") == "active"), "") or "postgresql"
    levels = []
    if typ == "dimension":
        member = ke_db.psql_csv(
            "SELECT member_key FROM analytics.dimension WHERE dimension_id=%s"
            % _q(resolved))
        member_key = (member[0].get("member_key") if member else "") or ""
        levels = ke_db.psql_csv(
            "SELECT level_no, level_name, attribute_code, formula_kind, "
            "       formula_params::text AS formula_params, data_type "
            "  FROM analytics.dimension_level WHERE dimension_id=%s "
            " ORDER BY level_no" % _q(resolved))
        for lv in levels:
            lv["formula_sql"] = render_formula(
                lv.get("formula_kind") or "direct", db_type,
                member_key, lv.get("formula_params") or "{}")
    for row in rows:
        row["field_mappings"] = _json(row.get("field_mappings"), [])
        row["enum_mappings"] = _json(row.get("enum_mappings"), [])
        row["mapping_object_type"] = typ
        row["mapping_object_id"] = resolved
        row["mapping_service_id"] = row.get("service_id")
        row["levels"] = levels
    fact_tables = []
    invalid_sources = []
    mapping_error = ""
    if typ == "fact":
        fact_tables = ke_db.psql_csv(
            "SELECT table_id, source_schema, source_table, role, grain_keys::text "
            "  FROM analytics.fact_table WHERE fact_id=%s AND status='active' "
            " ORDER BY sort_order, table_id" % _q(resolved))
        keys = {(str(t.get("source_schema") or ""), str(t.get("source_table") or ""))
                for t in fact_tables}
        for row in rows:
            for m in row.get("field_mappings") or []:
                if str(m.get("source_type") or "mcp_table") != "mcp_table":
                    continue
                schema = str(m.get("source_schema") or "")
                table = str(m.get("source_table") or "")
                if table and (schema, table) not in keys:
                    invalid_sources.append({
                        "mapping_id": m.get("mapping_id"),
                        "semantic_kind": m.get("semantic_kind"),
                        "semantic_id": m.get("semantic_id"),
                        "source_schema": schema,
                        "source_table": table,
                    })
        if not fact_tables:
            mapping_error = "fact_table_missing"
        elif invalid_sources:
            mapping_error = "fact_source_not_fact_table"
        for row in rows:
            row["fact_tables"] = fact_tables
    active_rows = [r for r in rows if r.get("service_status") == "active"]
    service_missing = False
    if sid and not rows:
        service = ke_db.psql_csv(
            "SELECT service_id FROM analytics.mcp_service "
            " WHERE service_id=%s AND status='active'" % _q(sid))
        service_missing = not service
    has_mapping = any(r.get("field_mappings") for r in active_rows)
    if mapping_error:
        status, ok = "missing", False
    elif (rows and not active_rows) or service_missing:
        status, ok = "missing", False
    elif active_rows and has_mapping:
        status, ok = "mapped", True
    elif active_rows:
        status, ok = "missing", False
    elif typ == "dimension" and levels:
        # 维度可以没有独立 binding：直接列/公式维度从事实 binding 或 formula_sql 取。
        status, ok = "formula_only", True
    else:
        status, ok = "missing", False
    hint = ""
    if not ok:
        if mapping_error == "fact_table_missing":
            hint = "事实没有 fact_table 组成；请先登记事实表，再调用 mapping_lookup"
        elif mapping_error == "fact_source_not_fact_table":
            hint = ("事实字段映射到了未登记/维表来源；请只映射事实表，"
                    "维表交给 Dimension 的 binding + field_mapping")
        elif active_rows:
            hint = "active binding 缺少 active field_mapping；按缺映射处理"
        else:
            hint = ("MCP 服务未 active；请检查 mapping_service_id 或服务状态"
                    if rows else
                    "没有 active binding/field_mapping；请检查 mapping_service_id 或对象 ID")
    elif status == "formula_only" and not rows:
        hint = ("该维度无独立 binding：使用 levels[].formula_sql；"
                "直接列维度同时参考事实 binding 的 field_mapping")
    elif len(rows) > 1:
        hint = "多个服务可用，请让用户选择"
    elif how != "canonical":
        hint = ("输入不是 canonical mapping_object_id，已兼容解析为 `%s`；"
                "后续请直接使用知识页的 mapping_object_id" % resolved)
    return {"ok": ok, "status": status,
            "mapping_object_type": typ, "mapping_object_id": resolved,
            "input_mapping_object_id": oid, "resolved_from": how,
            "mapping_service_id": sid or None,
            "bindings": rows, "levels": levels, "fact_tables": fact_tables,
            "invalid_sources": invalid_sources,
            "mapping_error": mapping_error, "hint": hint}


def _scenario_join_invalid(spec: dict) -> list[dict]:
    """scenario_join 的左右表必须属于该场景来源事实的 fact_table。"""
    joins = spec.get("joins") or []
    if not joins:
        return []
    fact_ids = [str(f.get("fact_id")) for f in (spec.get("facts") or [])
                if f.get("fact_id")]
    if not fact_ids:
        return list(joins)
    rows = ke_db.psql_csv(
        "SELECT source_schema, source_table FROM analytics.fact_table "
        " WHERE status='active' AND fact_id IN (%s)"
        % ",".join(_q(x) for x in fact_ids))
    keys = {(str(r.get("source_schema") or ""), str(r.get("source_table") or ""))
            for r in rows}
    invalid = []
    for j in joins:
        left = (str(j.get("left_schema") or ""), str(j.get("left_table") or ""))
        right = (str(j.get("right_schema") or ""), str(j.get("right_table") or ""))
        if left not in keys or right not in keys:
            invalid.append(j)
    return invalid


def scenario_lookup(scenario_id: str = "", mapping_object_id: str = "",
                    mapping_service_id: str = "", intent: str = "") -> dict:
    """按场景/事实/服务/意图查标准场景候选（只读，不生成页面）。

    有多个候选或候选存在多条 JOIN 路径时返回 requires_user_confirmation。
    """
    if scenario_id:
        spec = scenario_spec(scenario_id)
        invalid = _scenario_join_invalid(spec)
        if invalid:
            return {"ok": False, "error": "scenario_join_not_fact_table",
                    "scenario": None, "candidates": [spec], "count": 1,
                    "invalid_joins": invalid,
                    "requires_user_confirmation": False,
                    "hint": "scenario_join 只能记录事实表↔事实表；维表路径交给 fact_dimension"}
        return {"ok": True, "scenario": spec, "candidates": [spec], "count": 1,
                "requires_user_confirmation": len(spec.get("joins") or []) > 1}
    if mapping_object_id:
        fact = ke_db.psql_csv(
            "SELECT fact_id FROM analytics.fact WHERE fact_id=%s"
            % _q(mapping_object_id))
        if not fact:
            return {"ok": False, "error": "invalid_mapping_object",
                    "scenario": None, "candidates": [], "count": 0,
                    "requires_user_confirmation": False,
                    "hint": "mapping_object_id 必须是事实的 fact_id；先调用 mapping_lookup"}
        if mapping_service_id:
            active = ke_db.psql_csv(
                "SELECT binding_id FROM analytics.binding "
                " WHERE object_type='fact' AND object_id=%s AND service_id=%s "
                "   AND status='active'" %
                (_q(mapping_object_id), _q(mapping_service_id)))
            if not active:
                return {"ok": False, "error": "service_mismatch",
                        "scenario": None, "candidates": [], "count": 0,
                        "requires_user_confirmation": False,
                        "hint": "事实在该 MCP 服务下没有 active binding；不得用场景 SQL 猜字段"}
    rows = ke_db.psql_csv(
        "SELECT * FROM analytics.v_scenario_detail WHERE status='active' "
        "ORDER BY scenario_id")
    terms = [x for x in (intent or "").lower().replace("，", " ").replace(",", " ").split()
             if x]
    out = []
    for row in rows:
        spec = dict(row)
        for key in ("joins", "filters", "facts", "common_services"):
            spec[key] = _json(spec.get(key), [])
        facts = spec.get("facts") or []
        if mapping_object_id and not any(f.get("fact_id") == mapping_object_id for f in facts):
            continue
        if mapping_service_id and spec.get("service_id") != mapping_service_id:
            continue
        hay = " ".join([str(spec.get("name") or ""), str(spec.get("description") or "")] +
                       [str(f.get("fact_name") or "") for f in facts])
        score = sum(1 for t in terms if t in hay.lower())
        spec["match_score"] = score
        spec["match_reasons"] = [t for t in terms if t in hay.lower()]
        out.append(spec)
    invalid = []
    for spec in out:
        bad = _scenario_join_invalid(spec)
        if bad:
            invalid.append({"scenario_id": spec.get("scenario_id"),
                            "joins": bad})
    if invalid:
        return {"ok": False, "error": "scenario_join_not_fact_table",
                "scenario": None, "candidates": [], "count": 0,
                "invalid_scenario_joins": invalid,
                "requires_user_confirmation": False,
                "hint": "scenario_join 只能记录事实表↔事实表；请检查场景配置"}
    out.sort(key=lambda x: (-int(x.get("match_score") or 0), str(x.get("scenario_id"))))
    ambiguous = (len(out) > 1 and
                 (out[0].get("match_score") == out[1].get("match_score")
                  or not out[0].get("match_score")))
    multi_join = any(len(x.get("joins") or []) > 1 for x in out)
    return {"ok": True,
            "scenario": out[0] if len(out) == 1 else None,
            "candidates": out, "count": len(out),
            "requires_user_confirmation": bool(ambiguous or multi_join),
            "reason": ("multiple_join_paths" if multi_join else
                       "ambiguous_scenario_match" if ambiguous else "")}
