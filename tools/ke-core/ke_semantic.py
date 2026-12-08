"""标准取数场景 → 语义层提取（只读计划 + 用户确认后写入）。

职责
----
* `scenario_semantic_plan`：**只读**。验证场景 SQL 执行前置条件（service/binding），
  扫描 SQL 表与列，和现有 Fact 语义层比对，列出缺失指标/字段/派生指标/维度/映射，
  并生成 questions（blocking=事实/口径歧义；optional=中文名/枚举补充）。
* `scenario_semantic_apply`：**唯一写入口**。必须带 `plan_id`；真正写库还要
  `confirm=true,dry_run=false`，`dry_run=true` 可无 confirm 预览。只写 `analytics`
  配置表，写完调用 `ke_analytics.sync_pages` 同步页面与图关系。

设计边界
--------
* SQL 是第一语义来源：中文列别名给名称/枚举，聚合与 FILTER 给口径；`answers` 只补
  SQL 提不出的语义（单位、说明、可加性、值域等），不重复 SQL 已有内容；
* 缺中文名/枚举只产生**非阻断** questions，用 SQL alias/列名/物理值兜底；只有事实选择、
  建事实、指标口径冲突等真实歧义才阻断；
* 语义字段名、中文含义、枚举标签一律来自 SQL/配置/用户回答，**不猜**；
* 事实字段只能映射 `analytics.fact_table` 登记的事实表；维表交给 Dimension；
* `scenario_join` 只写事实表↔事实表，维度 JOIN 不写入；
* 写操作默认开启，可用环境变量 `BODHI_ANALYTICS_WRITE=0` 关闭（kill switch）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any

import ke_analytics
import ke_db
import ke_semantic_sql


def _s(value: Any) -> str:
    return "" if value is None else str(value)


def _q(value: Any) -> str:
    return ke_db.sql_str(_s(value))


def _rows(sql: str) -> list[dict]:
    return ke_db.psql_csv(sql)


def _one(sql: str) -> dict:
    rows = _rows(sql)
    return rows[0] if rows else {}


_CJK = re.compile(r"[\u4e00-\u9fff]")


def _has_cjk(text: Any) -> bool:
    return bool(_CJK.search(_s(text)))


def _canonical_json(value: Any) -> str:
    """稳定 JSON：审计 digest 与 plan 指纹共用（UTF-8 原文、键排序、紧凑分隔）。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _digest(value: Any) -> str:
    """审计 fingerprint：空值返回空字符串；**不进 plan_id**（plan_id 只覆盖有效写计划）。"""
    if not value:
        return ""
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()[:32]


FACT_TABLE_ROLES = ("primary", "secondary", "detail")


def _table_role(table: dict) -> str:
    """fact_table.role 归一；未知/缺失按 secondary（不读已废弃的布尔列）。"""
    role = _s((table or {}).get("role")).strip().lower()
    return role if role in FACT_TABLE_ROLES else "secondary"


# answers 只回答 SQL 提不出的语义；表角色走工具参数/SQL/已登记配置，不放进 answers。
# `labels` 只接受“主名称字符串”；`aliases`/`synonyms` 是已有对象的同义词（写 synonyms）。
ANSWER_KEYS = ("labels", "aliases", "synonyms", "enums", "metrics", "fields",
               "fact", "by_scenario", "field_comments")
SEMANTIC_ROLES = ("grain_key", "dimension_key", "measure", "descriptive",
                  "filter", "timestamp")


def _alias_values(value: Any) -> list[str]:
    """aliases/synonyms 值归一：字符串、字符串列表或 `{synonyms:[...]}`。"""
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            for text in _alias_values(item):
                if text not in out:
                    out.append(text)
        return out
    if isinstance(value, dict):
        for key in ("synonyms", "aliases", "values", "value"):
            if key in value:
                return _alias_values(value.get(key))
    return []


def _alias_map(answers: Any) -> dict:
    """合并 `aliases`/`synonyms` 两个 supplement：`{目标: [同义词...]}`。"""
    raw = answers if isinstance(answers, dict) else {}
    out: dict[str, list[str]] = {}
    for key in ("aliases", "synonyms"):
        value = raw.get(key)
        if not isinstance(value, dict):
            continue
        for target, items in value.items():
            name = _s(target).strip()
            if not name:
                continue
            bucket = out.setdefault(name, [])
            for text in _alias_values(items):
                if text not in bucket:
                    bucket.append(text)
    return out


def _label_map(answers: Any) -> tuple[dict, list[str]]:
    """`labels` 只接受主名称字符串；dict/list 值一律丢弃并回报（不猜）。"""
    raw = (answers or {}).get("labels") if isinstance(answers, dict) else {}
    if not isinstance(raw, dict):
        return {}, []
    kept: dict = {}
    dropped: list[str] = []
    for key, value in raw.items():
        name = _s(key).strip()
        if not name:
            continue
        if isinstance(value, str) and value.strip():
            kept[name] = value.strip()
        else:
            dropped.append("labels.%s" % name)
    return kept, dropped


def _clean_answers(answers: Any) -> tuple[dict, list[str]]:
    """只保留契约 key；返回 (clean, 被忽略/丢弃的 key 列表)。"""
    raw = answers if isinstance(answers, dict) else {}
    clean: dict = {}
    for key in ANSWER_KEYS:
        value = raw.get(key)
        if isinstance(value, dict):
            clean[key] = json.loads(json.dumps(value, ensure_ascii=False))
    labels, dropped = _label_map(clean)
    if labels:
        clean["labels"] = labels
    else:
        clean.pop("labels", None)
    aliases = _alias_map(clean)
    if aliases:
        clean["aliases"] = aliases
    # synonyms 是 aliases 的等价入口，归一后只保留一个 key，避免重复扫描。
    clean.pop("synonyms", None)
    wrong_type = [key for key in ("labels", "aliases", "synonyms")
                  if key in raw and not isinstance(raw.get(key), dict)]
    ignored = sorted(_s(key) for key in raw if key not in ANSWER_KEYS)
    return clean, sorted(set(ignored + dropped + wrong_type))


def _clean_decisions(decisions: Any) -> tuple[dict, list[str]]:
    """Decisions are keyed by stable question id; values are option/action maps."""
    raw = decisions if isinstance(decisions, dict) else {}
    clean: dict = {}
    for key, value in raw.items():
        qid = _s(key).strip()
        if not qid:
            continue
        if isinstance(value, str):
            clean[qid] = {"option": value.strip()}
        elif isinstance(value, dict):
            item = {k: v for k, v in value.items() if k in ("option", "action", "reason", "value")}
            if item:
                clean[qid] = item
    return clean, sorted(_s(key) for key in raw if _s(key).strip() and _s(key) not in clean)


def _split_inputs(answers: Any, decisions: Any = None,
                  supplements: Any = None) -> tuple[dict, dict, list[str]]:
    """Normalize legacy answers / new supplements / decisions.

    ``answers`` remains a compatibility envelope: top-level legacy keys are treated
    as supplements.  New callers should use ``supplements`` and ``decisions``.
    Scenario ``sql_semantics.answers`` is intentionally never read here.
    """
    raw = answers if isinstance(answers, dict) else {}
    nested_supp = raw.get("supplements") if isinstance(
        raw.get("supplements"), dict) else {}
    nested_dec = raw.get("decisions") if isinstance(
        raw.get("decisions"), dict) else {}
    legacy_supp = {k: v for k, v in raw.items()
                   if k not in ("decisions", "supplements")}
    merged_supp = _merge_answers(nested_supp, legacy_supp)
    merged_supp = _merge_answers(merged_supp, supplements if isinstance(
        supplements, dict) else {})
    clean_supp, ignored = _clean_answers(merged_supp)
    merged_dec = {}
    if nested_dec:
        merged_dec.update(nested_dec)
    if isinstance(decisions, dict):
        merged_dec.update(decisions)
    clean_dec, ignored_dec = _clean_decisions(merged_dec)
    return clean_supp, clean_dec, sorted(set(ignored + ignored_dec))


def _scoped_answers(answers: dict, scenario_id: str) -> dict:
    """全局 answers + `by_scenario[scenario_id]` 局部覆盖；移除 by_scenario 避免递归。"""
    out = json.loads(json.dumps(answers or {}, ensure_ascii=False))
    overrides = (out.get("by_scenario") or {}).get(_s(scenario_id)) or {}
    out.pop("by_scenario", None)
    for key, value in (overrides or {}).items():
        if key not in ANSWER_KEYS or key == "by_scenario":
            continue
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key].update(value)
        elif isinstance(value, dict):
            out[key] = value
    return out


def _scenario_id_list(scenario_id: Any = "", scenario_ids: Any = None) -> list[str]:
    """`scenario_ids`（列表或逗号字符串）优先，空时回退 `scenario_id`；去重保序。"""
    raw = scenario_ids
    if isinstance(raw, str):
        raw = [x for x in re.split(r"[,\s]+", raw) if x.strip()]
    ids = [_s(x).strip() for x in (raw or []) if _s(x).strip()]
    if not ids and _s(scenario_id).strip():
        ids = [_s(scenario_id).strip()]
    return list(dict.fromkeys(ids))


def _table_overrides(value: Any, kind: str = "fact") -> list[dict]:
    """`fact_table` / `dimension_tables` 入参归一。

    兼容 `"schema.table"`、`"t1,t2"`、`{"schema","table","role","grain_keys"}` 及列表。
    事实表未显式给 role 时：第一张表按 primary，其余 secondary。
    """
    items = value if isinstance(value, (list, tuple)) else [value]
    out: list[dict] = []
    for item in items:
        if item in (None, "", {}):
            continue
        if isinstance(item, dict):
            schema = _s(item.get("source_schema") or item.get("schema")).strip()
            table = _s(item.get("source_table") or item.get("table")).strip()
            if not schema and "." in table:
                schema, table = _split_qualified(table)
            grain = item.get("grain_keys") or item.get("grain") or []
            if isinstance(grain, str):
                grain = [x for x in re.split(r"[,+]", grain) if x.strip()]
            role = _s(item.get("role")).strip().lower()
            if table:
                out.append({"source_schema": schema, "source_table": table,
                            "role": role, "grain_keys": [x.strip() for x in grain
                                                         if _s(x).strip()]})
            continue
        for part in [p.strip() for p in _s(item).split(",") if p.strip()]:
            schema, table = _split_qualified(part)
            if table:
                out.append({"source_schema": schema, "source_table": table,
                            "role": "", "grain_keys": []})
    if kind == "dimension":
        for row in out:
            row["role"] = "dimension"
        return out
    has_primary = any(row["role"] == "primary" for row in out)
    for index, row in enumerate(out):
        if row["role"] not in FACT_TABLE_ROLES:
            row["role"] = "primary" if (not has_primary and index == 0) else "secondary"
            has_primary = has_primary or row["role"] == "primary"
    return out


def _stable_code(prefix: str, *parts: Any) -> str:
    """中文/非英文别名 → 稳定 code：同输入永远同 code，跨场景可复用。"""
    text = "|".join(_s(part).strip() for part in parts if _s(part).strip())
    return "%s_%s" % (prefix, hashlib.sha1(text.encode("utf-8")).hexdigest()[:8])


def _metric_formula_key(cand: dict) -> tuple:
    """指标口径键：聚合/来源列/过滤，或派生表达式。"""
    if cand.get("kind") == "derived_metric":
        return ("derived_metric", _s(cand.get("expression")))
    source = cand.get("source") or {}
    aggregation = _s(cand.get("aggregation")).lower()
    # 业务“次数”是行计数；不同场景用 count(tool_code)/count(tool_call_id)
    # 表达同一口径时，不应因计数列不同被误判成两个指标。
    # count(DISTINCT col) 仍保留来源列，distinct 口径必须区分。
    if aggregation == "count":
        return ("base_metric", "count", _s(cand.get("filter")))
    return ("base_metric", aggregation,
            _s(source.get("schema")), _s(source.get("table")),
            _s(source.get("column")), _s(cand.get("filter")))


def _metric_identity(cand: dict) -> tuple:
    """去重键 = 名称 + 口径；同名不同口径会保留为冲突项，不静默覆盖。"""
    label = _norm(cand.get("label") or cand.get("alias") or cand.get("code"))
    return (label,) + _metric_formula_key(cand)


def _ident(text: Any, fallback: str = "item") -> str:
    value = re.sub(r"[^a-z0-9_]+", "_", _s(text).lower()).strip("_")
    if not value:
        return fallback
    if value[0].isdigit():
        value = "c_" + value
    return value or fallback


def _norm(text: Any) -> str:
    return ke_analytics._normalize_text(_s(text))


def _sim(text_a: Any, text_b: Any) -> float:
    return ke_analytics._term_score(_s(text_a), _s(text_b))


def _norm_filter(expr: Any) -> str:
    """把过滤条件归一成可比较文本：去别名、`NOT x` → `x = false`、裸列 → `col = true`。"""
    text = re.sub(r"\b[A-Za-z_]\w*\s*\.", "", _s(expr))
    text = re.sub(r"\s+", " ", text).strip().lower()
    text = re.sub(r"^not\s+([a-z_]\w*)$", r"\1 = false", text)
    if re.fullmatch(r"[a-z_]\w*", text):
        text = text + " = true"
    return re.sub(r"\s*=\s*", "=", text)


def _norm_expr(expr: Any, aliases: list[str] | None = None) -> str:
    text = ke_semantic_sql.normalize_expression(_s(expr), aliases)
    if re.fullmatch(r"[a-z_]\w*", text):
        text = text + "=true"
    return text


def _default_additivity(cand: dict) -> str:
    """聚合方式 → 默认可加性；distinct/avg/min/max 不可直接相加。

    注意：这里不是“业务判断”，只是避免把 count_distinct/avg 误标成 additive。
    真正的 semi_additive 仍由 answers.additivity / additivity_scope 覆盖。
    """
    aggregation = _s(cand.get("aggregation")).lower()
    if cand.get("distinct") or aggregation in (
            "count_distinct", "avg", "min", "max", "none"):
        return "non_additive"
    return "additive"


def _infer_unit(source_column: str, name: str, aggregation: str) -> str:
    """从物理列后缀/指标名推断通用单位；业务单位仍优先 answers.unit。"""
    column = _s(source_column).lower()
    for suffix, unit in (("_ms", "ms"), ("_chars", "字符"), ("_bytes", "字节"),
                         ("_tokens", "token"), ("_token", "token"),
                         ("_pct", "%"), ("_percent", "%")):
        if column.endswith(suffix):
            return unit
    text = _s(name)
    for token, unit in (("字符数", "字符"), ("字节数", "字节"),
                        ("耗时", "ms"), ("时长", "ms"),
                        ("次数", "次"), ("个数", "个"), ("数量", "个"),
                        ("百分比", "%"), ("占比", "%"), ("比例", "%")):
        if token in text:
            return unit
    if "token" in text.lower():
        return "token"
    if text.endswith("率"):
        return "%"
    return ""


def _measure_expression(cand: dict, source: dict) -> str:
    """聚合前的行级表达式：count(*) 用 *，其余保留列/表达式。"""
    aggregation = _s(cand.get("aggregation")).lower()
    arg = _s(cand.get("arg")).strip()
    if arg:
        if arg == "*":
            return "*"
        match = re.search(r"(?:[A-Za-z_]\w*\.)?([A-Za-z_]\w*)\s*$", arg)
        return match.group(1) if match else arg
    if aggregation == "count":
        return "*"
    return _s(source.get("column")) or "*"


def _default_filter_description(expr: str) -> str:
    text = _s(expr).strip()
    return ("过滤条件：%s" % text) if text else "无"


def _default_metric_description(cand: dict, name: str, aggregation: str,
                                measure: str, filter_expr: str,
                                grain: str) -> str:
    """没有 answers.description 时生成可读口径；不替代业务定义，只做兜底。"""
    aggregation = _s(aggregation).lower()
    measure = _s(measure) or "*"
    if aggregation == "count_distinct":
        text = "统计 %s 的不同取值数" % measure
    elif aggregation == "count":
        text = ("统计记录数" if measure == "*"
                else "统计 %s 的非空记录数" % measure)
    elif aggregation == "sum":
        text = "对 %s 求和" % measure
    elif aggregation == "avg":
        text = "对 %s 求算术平均（空值不参与分母）" % measure
    elif aggregation == "min":
        text = "取 %s 的最小值" % measure
    elif aggregation == "max":
        text = "取 %s 的最大值" % measure
    else:
        text = "按 %s 计算 %s" % (aggregation, measure)
    filter_expr = _s(filter_expr)
    if filter_expr:
        text += "；过滤条件：%s" % filter_expr
    if _s(grain):
        text += "；事实粒度：%s" % _s(grain)
    return text + "。"


_MEASURE_AGGREGATIONS = ("sum", "avg", "min", "max")
_SQL_TOKEN_STOP = {
    "and", "or", "not", "is", "in", "like", "between", "as", "case", "when",
    "then", "else", "end", "null", "true", "false", "distinct", "filter",
    "where", "over", "partition", "by", "order", "rows", "range", "asc",
    "desc", "cast", "coalesce", "nullif", "if", "numeric", "integer", "text",
    "varchar", "decimal", "bigint", "double", "float", "date", "timestamp",
    "interval", "current", "default", "unknown",
}


def _plain_sql_columns(expression: str) -> list[str]:
    """Extract unqualified column names from one SQL expression.

    The scanner intentionally keeps only ``alias.column`` refs. Measure
    inference also needs bare columns such as ``sum(call_count)``. Strings,
    comments, casts and function names are removed first; CASE branches only
    inspect THEN/ELSE so filter predicates are not misread as measures.
    """
    text = ke_semantic_sql._mask(_s(expression))
    if re.search(r"\bcase\b", text, re.I):
        branches = re.findall(
            r"\b(?:then|else)\s+(.+?)(?=\bwhen\b|\belse\b|\bend\b)",
            text, flags=re.I | re.S)
        if branches:
            text = " ".join(branches)
    text = re.sub(r"::\s*[A-Za-z_][A-Za-z0-9_]*", " ", text)
    text = re.sub(r"\b[A-Za-z_][A-Za-z0-9_]*\s*(?=\()", " ", text)
    found: list[str] = []
    for match in re.finditer(
            r"(?<![.\w])([A-Za-z_][A-Za-z0-9_]*)(?!\s*\.)", text):
        token = match.group(1)
        if token.lower() not in _SQL_TOKEN_STOP and token not in found:
            found.append(token)
    return found


def _aggregate_calls(expression: str) -> list[tuple[str, str]]:
    """Return ``(func, arg)`` for aggregate calls in an expression."""
    text = ke_semantic_sql._mask(_s(expression))
    calls: list[tuple[str, str]] = []
    seen = set()
    for match in re.finditer(
            r"\b(count|sum|avg|min|max)\s*\(", text, re.I):
        open_index = match.end() - 1
        close_index = ke_semantic_sql._paren_end(text, open_index)
        if close_index < 0:
            continue
        arg = text[open_index + 1:close_index].strip()
        arg = re.sub(r"^distinct\s+", "", arg, flags=re.I).strip()
        key = (match.group(1).lower(), arg)
        if key not in seen:
            seen.add(key)
            calls.append(key)
    return calls


def _measure_refs(expression: str) -> list[tuple[str, str]]:
    """Return ``(alias, column)``/``("", column)`` refs for a measure arg."""
    text = ke_semantic_sql._mask(_s(expression))
    if re.search(r"\bcase\b", text, re.I):
        branches = re.findall(
            r"\b(?:then|else)\s+(.+?)(?=\bwhen\b|\belse\b|\bend\b)",
            text, flags=re.I | re.S)
        if branches:
            text = " ".join(branches)
    refs: list[tuple[str, str]] = []
    for ref in ke_semantic_sql._colrefs(text):
        refs.append((_s(ref.get("alias")), _s(ref.get("column"))))
    for column in _plain_sql_columns(text):
        refs.append(("", column))
    out = []
    for alias, column in refs:
        key = (alias.lower(), column.lower())
        if column and key not in {(a.lower(), c.lower()) for a, c in out}:
            out.append((alias, column))
    return out


def _infer_measure_columns(parsed: dict, role_of, resolve,
                           primary_key: list | None) -> dict:
    """Infer measure source columns from every SELECT aggregate formula.

    This is intentionally based on the current SQL, not only on already
    persisted derived metrics: ``sum(a) / NULLIF(sum(b), 0)`` marks both
    ``a`` and ``b`` as measures on the first extraction.
    """
    primary = tuple(primary_key or [])
    out: dict[tuple, dict] = {}
    for column in parsed.get("columns") or []:
        if not column.get("aggregation") and not column.get("expression_language"):
            continue
        expression = _s(column.get("expression"))
        calls = _aggregate_calls(expression)
        if not calls and _s(column.get("aggregation")).lower() in _MEASURE_AGGREGATIONS:
            calls = [(_s(column.get("aggregation")).lower(),
                      _s(column.get("arg")))]
        found: list[tuple[tuple, str]] = []
        for func, arg in calls:
            if func not in _MEASURE_AGGREGATIONS:
                continue
            for alias, name in _measure_refs(arg):
                if alias:
                    key = tuple(resolve({"alias": alias, "column": name}))
                elif len(primary) >= 2:
                    key = (primary[0], primary[1], name)
                else:
                    continue
                if len(key) < 3 or not all(key) or role_of(key) != "fact":
                    continue
                normalized = (_s(key[0]).lower(), _s(key[1]).lower(),
                              _s(key[2]).lower())
                found.append((normalized, func))
        # A derived formula may contain several aggregates. Only assign the
        # metric alias as the field name when it has one unique measure source;
        # a ratio of two measures keeps column names instead of duplicating the
        # result metric name onto both inputs.
        label = ((_s(column.get("label")) or _s(column.get("alias")))
                 if len({key for key, _func in found}) == 1 else "")
        for normalized, func in found:
            info = out.setdefault(normalized, {
                "schema": normalized[0], "table": normalized[1],
                "column": normalized[2], "aggregation": func,
                "formula": expression, "label": "",
            })
            if label and not _s(info.get("label")):
                info["label"] = label
    return out


def _semantic_role(role: str, cand: dict) -> str:
    """把现有 UI role 归一到事实字段语义角色。"""
    explicit = _s(cand.get("semantic_role"))
    if explicit:
        return explicit
    column = _s(cand.get("column")).lower()
    if column.endswith(("_time", "_date", "_hour", "_ts")):
        return "timestamp"
    if cand.get("boolean") or _s(role) == "filter":
        return "filter"
    if _s(role) == "key":
        return "dimension_key"
    return "descriptive"


def _synonyms(*values: Any) -> list[str]:
    out: list[str] = []
    for value in values:
        text = _s(value).strip()
        if text and text not in out:
            out.append(text)
    return out


def _metric_grain(analysis: dict) -> str:
    key = tuple((analysis or {}).get("primary_fact_table") or [])
    grain = ((analysis or {}).get("table_grains") or {}).get(key) or []
    return ", ".join(_s(x) for x in grain if _s(x))


def _write_enabled() -> bool:
    return _s(os.environ.get("BODHI_ANALYTICS_WRITE", "1")).strip().lower() \
        not in ("0", "false", "off", "no")


# ---------------------------------------------------------------------------
# 配置读取
# ---------------------------------------------------------------------------
def _json_one(sql):
    raw = _s(ke_db.psql(sql)).strip()
    return json.loads(raw) if raw else {}


def _load_catalog() -> dict:
    active = _q("active")
    dimension = _q("dimension")
    dot = _q(".")
    payload = _json_one(
        "SELECT jsonb_build_object("
        "%s, coalesce((SELECT jsonb_agg(to_jsonb(f) ORDER BY f.fact_id) "
        "FROM analytics.fact f WHERE f.status=%s), jsonb_build_array()),"
        "%s, coalesce((SELECT jsonb_agg(to_jsonb(t) ORDER BY t.fact_id, t.sort_order, t.table_id) "
        "FROM analytics.fact_table t WHERE t.status=%s), jsonb_build_array()),"
        "%s, coalesce((SELECT jsonb_agg(to_jsonb(d) ORDER BY d.dimension_id) "
        "FROM analytics.dimension d WHERE d.status=%s), jsonb_build_array()),"
        "%s, coalesce((SELECT jsonb_agg(to_jsonb(t) ORDER BY t.dimension_id, t.sort_order, t.table_id) "
        "FROM analytics.dimension_table t WHERE t.status=%s), jsonb_build_array()),"
        "%s, coalesce((SELECT jsonb_agg(to_jsonb(b) ORDER BY b.dimension_id) "
        "FROM (SELECT DISTINCT object_id AS dimension_id FROM analytics.binding "
        "WHERE object_type=%s AND status=%s) b), jsonb_build_array()),"
        "%s, coalesce((SELECT jsonb_agg(to_jsonb(x) ORDER BY x.dimension_id, x.sort_order) "
        "FROM (SELECT b.object_id AS dimension_id, m.semantic_kind, m.semantic_id, "
        "m.source_schema, m.source_table, m.source_column, "
        "split_part(m.semantic_id, %s, 2) AS semantic_code, m.sort_order "
        "FROM analytics.binding b JOIN analytics.field_mapping m "
        "ON m.binding_id=b.binding_id AND m.status=%s "
        "WHERE b.object_type=%s AND b.status=%s) x), jsonb_build_array())"
        ")" % (_q("facts"), active, _q("fact_tables"), active,
               _q("dimensions"), active, _q("dimension_tables"), active,
               _q("dimension_bindings"), dimension, active,
               _q("dimension_columns"), dot, active, dimension, active))
    payload = payload or {}
    facts = payload.get("facts") or []
    fact_tables = payload.get("fact_tables") or []
    dimensions = payload.get("dimensions") or []
    dim_tables = payload.get("dimension_tables") or []
    dim_bindings = payload.get("dimension_bindings") or []
    dim_columns = payload.get("dimension_columns") or []
    for row in fact_tables:
        row["grain_keys"] = ke_analytics._json(row.get("grain_keys"), [])
        if "role" not in row:
            raise RuntimeError(
                "analytics schema v1.5 required: fact_table.role 缺失；"
                "先执行 sql/analytics/016_analytics_v15.sql")
    by_id = {row["fact_id"]: row for row in facts}
    for row in facts:
        row["tables"] = []
    for row in fact_tables:
        if row["fact_id"] in by_id:
            by_id[row["fact_id"]]["tables"].append(row)
    return {
        "facts": facts,
        "facts_by_id": by_id,
        "fact_tables": fact_tables,
        "fact_table_keys": {(_s(r.get("source_schema")), _s(r.get("source_table"))) for r in fact_tables},
        "dimensions": dimensions,
        "dimensions_by_id": {row["dimension_id"]: row for row in dimensions},
        "dimension_tables": dim_tables,
        "dimension_table_keys": {(_s(r.get("source_schema")), _s(r.get("source_table"))) for r in dim_tables},
        "dimension_table_map": {(_s(r.get("source_schema")), _s(r.get("source_table"))): r.get("dimension_id") for r in dim_tables},
        "dimension_binding_ids": {r["dimension_id"] for r in dim_bindings},
        "dimension_columns": dim_columns,
    }

def _load_fact_catalog(fact_id: str) -> dict:
    if not fact_id:
        return {"base_metrics": [], "derived_metrics": [], "fact_fields": [],
                "mappings": [], "fact_dimensions": [], "by_semantic": {}}
    active = _q("active")
    fq = _q(fact_id)
    fact = _q("fact")
    payload = _json_one(
        "SELECT jsonb_build_object("
        "%s, coalesce((SELECT jsonb_agg(to_jsonb(b) ORDER BY b.sort_order, b.metric_id) "
        "FROM analytics.base_metric b WHERE b.fact_id=%s AND b.status=%s), jsonb_build_array()),"
        "%s, coalesce((SELECT jsonb_agg(to_jsonb(d) ORDER BY d.sort_order, d.metric_id) "
        "FROM analytics.derived_metric d WHERE d.fact_id=%s AND d.status=%s), jsonb_build_array()),"
        "%s, coalesce((SELECT jsonb_agg(to_jsonb(f) ORDER BY f.sort_order, f.field_id) "
        "FROM analytics.fact_field f WHERE f.fact_id=%s AND f.status=%s), jsonb_build_array()),"
        "%s, coalesce((SELECT jsonb_agg(to_jsonb(x) ORDER BY x.sort_order, x.mapping_id) "
        "FROM (SELECT m.*, b.service_id FROM analytics.field_mapping m "
        "JOIN analytics.binding b ON b.binding_id=m.binding_id "
        "WHERE b.object_type=%s AND b.object_id=%s AND b.status=%s AND m.status=%s) x), jsonb_build_array()),"
        "%s, coalesce((SELECT jsonb_agg(to_jsonb(d) ORDER BY d.sort_order, d.dimension_id) "
        "FROM analytics.fact_dimension d WHERE d.fact_id=%s AND d.status=%s), jsonb_build_array())"
        ")" % (_q("base_metrics"), fq, active, _q("derived_metrics"), fq, active,
               _q("fact_fields"), fq, active, _q("mappings"), fact, fq, active, active,
               _q("fact_dimensions"), fq, active))
    payload = payload or {}
    base = payload.get("base_metrics") or []
    derived = payload.get("derived_metrics") or []
    fields = payload.get("fact_fields") or []
    mappings = payload.get("mappings") or []
    fact_dimensions = payload.get("fact_dimensions") or []
    by_semantic = {}
    for row in mappings:
        by_semantic.setdefault((_s(row.get("semantic_kind")), _s(row.get("semantic_id"))), []).append(row)
    return {
        "base_metrics": base, "derived_metrics": derived, "fact_fields": fields,
        "mappings": mappings, "fact_dimensions": fact_dimensions,
        "by_semantic": by_semantic,
    }

def _platform_service_meta(service_name: str) -> dict:
    """Resolve platform MCP service by the analytics service's exact name.

    The tool prefix is what the agent must use; a scenario bound to dsdf_mcp
    must not be executed with mcp_agent_diag_* even though tool names match.
    """
    name = _s(service_name).strip()
    if not name:
        return {}
    row = _one(
        "SELECT id, name, url, enabled FROM mcp_services "
        " WHERE deleted_at IS NULL AND name=%s "
        " ORDER BY created_at DESC LIMIT 1" % _q(name)) or {}
    if not row:
        # WeKnora names are often normalized (`dsdf_mcp` vs `dsdfmcp`).
        # This is an explicit display-name fallback only; no fuzzy matching.
        normalized = re.sub(r"[^a-z0-9]", "", name.lower())
        row = _one(
            "SELECT id, name, url, enabled FROM mcp_services "
            " WHERE deleted_at IS NULL AND lower(replace(name, '_', ''))=%s "
            " ORDER BY created_at DESC LIMIT 1" % _q(normalized)) or {}
    if not row:
        return {}
    enabled = row.get("enabled", True)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() not in ("0", "false", "no", "off")
    platform_name = _s(row.get("name")) or name
    return {"platform_service_id": _s(row.get("id")),
            "platform_service_name": platform_name,
            "platform_service_url": _s(row.get("url")),
            "platform_service_enabled": bool(enabled),
            "mcp_service_name": platform_name,
            "required_sql_tool_prefix": "mcp_%s_" % platform_name}


def _load_scenario(scenario_id: str) -> dict:
    row = _one(
        "SELECT s.*, m.service_name, m.database_type, m.status AS service_status "
        "  FROM analytics.scenario s "
        "  LEFT JOIN analytics.mcp_service m ON m.service_id=s.service_id "
        " WHERE s.scenario_id=%s" % _q(scenario_id))
    if row and row.get("sql_semantics"):
        try:
            row["sql_semantics"] = (
                row["sql_semantics"] if isinstance(row["sql_semantics"], (dict, list))
                else json.loads(str(row["sql_semantics"])))
        except Exception:  # noqa: BLE001
            row["sql_semantics"] = {}
    return row


def _merge_answers(base: dict | None, override: dict | None) -> dict:
    """场景自带 sql_semantics.answers + 用户 answers；用户值优先，dict 浅合并。"""
    out = json.loads(json.dumps(base or {}, ensure_ascii=False))
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key].update(value)
        else:
            out[key] = value
    return out


def _apply_field_comments(answers: dict) -> dict:
    """把 `field_comments: {字段名: 中文注释}` 归一成 labels + fields.description。

    这是给设计人员从 Excel 两列直接粘贴的入口；不要求写完整 answers。
    """
    out = json.loads(json.dumps(answers or {}, ensure_ascii=False))
    comments = out.get("field_comments") or {}
    if not isinstance(comments, dict):
        return out
    labels = out.setdefault("labels", {})
    fields = out.setdefault("fields", {})
    for field, comment in comments.items():
        field = _s(field).strip()
        text = _s(comment).strip()
        if not field or not text:
            continue
        # field_comments is the explicit field-comment source and wins over
        # labels/description copied from older answers or scenario metadata.
        labels[field] = text
        item = fields.setdefault(field, {})
        if isinstance(item, dict):
            item["description"] = text
    return out


def _scenario_facts(scenario_id: str) -> list[dict]:
    return _rows(
        "SELECT sf.fact_id, sf.sort_order, f.code, f.name "
        "  FROM analytics.scenario_fact sf "
        "  JOIN analytics.fact f ON f.fact_id=sf.fact_id AND f.status='active' "
        " WHERE sf.scenario_id=%s AND sf.status='active' "
        " ORDER BY sf.sort_order, sf.fact_id" % _q(scenario_id))


def _active_binding(fact_id: str, service_id: str) -> dict:
    return _one(
        "SELECT binding_id, binding_type FROM analytics.binding "
        " WHERE object_type='fact' AND object_id=%s AND service_id=%s "
        "   AND status='active' ORDER BY binding_id LIMIT 1"
        % (_q(fact_id), _q(service_id)))


def _service_bindings(fact_id: str) -> list[str]:
    return [_s(r.get("service_id")) for r in _rows(
        "SELECT DISTINCT service_id FROM analytics.binding "
        " WHERE object_type='fact' AND object_id=%s AND status='active'"
        % _q(fact_id))]



# ---------------------------------------------------------------------------
# SQL 扫描结果 → 语义候选（事实/维度/指标/字段）
# ---------------------------------------------------------------------------
def _split_qualified(value: str) -> tuple[str, str]:
    text = _s(value)
    if "." in text:
        schema, table = text.split(".", 1)
        return schema, table
    return "", text


def _dedupe_links(links: list[dict]) -> list[dict]:
    seen, out = set(), []
    for link in links:
        key = (link.get("dimension_id"), link.get("fact_key"),
               link.get("dimension_key"), link.get("join_type"))
        if key in seen:
            continue
        seen.add(key)
        out.append(link)
    return out


def _dedupe_warnings(warnings: list[dict]) -> list[dict]:
    seen, out = set(), []
    for item in warnings:
        key = json.dumps(item, ensure_ascii=False, sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def _is_boolean_column(parsed: dict, column: str) -> bool:
    """列在 WHERE/FILTER 里以布尔语义出现（裸列 / NOT 列 / = true|false）。"""
    texts = [c.get("filter") for c in parsed.get("columns") or []]
    texts += [f.get("expression") for f in parsed.get("filters") or []]
    for text in texts:
        normalized = _norm_filter(text)
        if normalized in ("%s=true" % _s(column).lower(),
                          "%s=false" % _s(column).lower()):
            return True
    return False


def _fact_primary_table(fact: dict) -> dict:
    """事实的主表：role=primary 优先，否则第一张表。"""
    tables = (fact or {}).get("tables") or []
    for table in tables:
        if _table_role(table) == "primary":
            return table
    return tables[0] if tables else {}


def _analysis_table_grain(analysis: dict, key: tuple) -> list:
    """分析结果里表级粒度键（参数覆盖或 SQL 声明）。"""
    grains = (analysis or {}).get("table_grains") or {}
    return list(grains.get(tuple(key)) or [])


def _metric_source(column: dict, fact_refs: list, role_of, catalog: dict,
                   fact_id: str = "", analysis: dict | None = None) -> dict:
    """聚合的来源物理列：count 取主表最细粒度键；其他优先聚合参数。

    事实尚未登记（空库/新建事实）时，回退到本次分析识别出的事实表。
    """
    agg = _s(column.get("aggregation")).lower()
    arg = _s(column.get("arg")).strip()
    # count(*) 没有可映射的物理列，回退主表粒度键；
    # count(col) / count(DISTINCT col) 的口径就是 arg 列，必须保留 fact_refs。
    if agg == "count" and not column.get("distinct") and arg in ("", "*"):
        fact_refs = []
    for ref in fact_refs:
        name = _s(ref[2])
        if re.search(r"(?:^|\.)%s$" % re.escape(name), arg):
            return {"schema": _s(ref[0]), "table": _s(ref[1]), "column": name}
    for ref in fact_refs:
        return {"schema": _s(ref[0]), "table": _s(ref[1]), "column": _s(ref[2])}
    fact = (catalog.get("facts_by_id") or {}).get(fact_id) or {}
    primary = _fact_primary_table(fact)
    if primary:
        grain = primary.get("grain_keys") or []
        return {"schema": _s(primary.get("source_schema")),
                "table": _s(primary.get("source_table")),
                "column": _s(grain[-1]) if grain else "*"}
    analysis = analysis or {}
    ordered = [analysis.get("primary_fact_table")] + list(analysis.get("fact_tables") or [])
    seen = set()
    for key in ordered:
        key = tuple(key or [])
        if len(key) < 2 or not (key[0] or key[1]) or key in seen:
            continue
        seen.add(key)
        grain = _table_grain(catalog, key) or _analysis_table_grain(analysis, key)
        return {"schema": _s(key[0]), "table": _s(key[1]),
                "column": _s(grain[-1]) if grain else "*"}
    for table in catalog.get("fact_tables") or []:
        if _s(table.get("source_schema")) and _s(table.get("source_table")):
            return {"schema": _s(table.get("source_schema")),
                    "table": _s(table.get("source_table")), "column": "*"}
    return {"schema": "", "table": "", "column": "*"}



def _join_links(parsed: dict, catalog: dict, role_of, mark) -> tuple[list, list]:
    """识别事实↔维度 JOIN；返回 (维度链接候选, 告警)。"""
    links, warnings = [], []
    for join in parsed.get("joins") or []:
        left = _split_qualified(join.get("left_table"))
        right = _split_qualified(join.get("right_table"))
        lrole, rrole = role_of(left), role_of(right)
        mark(left + (_s(join.get("left_column")),), "join")
        mark(right + (_s(join.get("right_column")),), "join")
        if {lrole, rrole} != {"fact", "dimension"}:
            if "unknown" in (lrole, rrole):
                warnings.append({
                    "kind": ("unknown_dimension_join" if "fact" in (lrole, rrole)
                             else "unknown_table_join"),
                    "tables": [list(left), list(right)],
                    "hint": "未登记 JOIN 表按 unknown 保留为告警，不阻断；可用 dimension_tables 指定角色",
                })
            continue
        if lrole == "fact":
            fact_table, fact_col = left, _s(join.get("left_column"))
            dim_table, dim_col = right, _s(join.get("right_column"))
        else:
            fact_table, fact_col = right, _s(join.get("right_column"))
            dim_table, dim_col = left, _s(join.get("left_column"))
        dimension_id = catalog["dimension_table_map"].get(
            (_s(dim_table[0]), _s(dim_table[1])), "")
        if not dimension_id:
            continue
        dim = catalog["dimensions_by_id"].get(dimension_id) or {}
        links.append({
            "dimension_id": dimension_id,
            "key_code": _s(dim.get("member_key")) or dim_col,
            "fact_key": fact_col, "dimension_key": dim_col,
            "join_type": "inner" if join.get("join_type") == "inner" else "left",
            "source": "join",
        })
    return links, warnings


def _direct_link(catalog: dict, column: str) -> dict | None:
    """事实列 = 无物理 binding 的维度 member_key → 直接列维度。"""
    for dim in catalog["dimensions"]:
        if dim["dimension_id"] in catalog["dimension_binding_ids"]:
            continue
        if _norm(dim.get("member_key")) == _norm(column):
            return {"dimension_id": dim["dimension_id"],
                    "key_code": _s(dim.get("member_key")) or column,
                    "fact_key": column, "dimension_key": column,
                    "join_type": "none", "source": "direct"}
    return None



def _collect_fields(parsed: dict, role_of, resolve, mark, usage: dict) -> list[dict]:
    """把 SELECT / WHERE / FILTER / GROUP BY 中的事实列收敛成字段候选。"""
    fields: list[dict] = []
    index: dict[tuple, dict] = {}

    def add(ref: tuple, use: str, alias: str = "", label: str = "") -> None:
        key = (_s(ref[0]), _s(ref[1]), _s(ref[2]))
        mark(key, use)
        item = index.get(key)
        if item is None:
            item = {"kind": "fact_field", "table": [key[0], key[1]],
                    "column": key[2], "alias": alias, "label": label,
                    "code": _ident(alias or key[2], key[2]),
                    "source": {"schema": key[0], "table": key[1],
                               "column": key[2]},
                    "role": "display", "usages": set()}
            index[key] = item
            fields.append(item)
        item["usages"].add(use)
        if alias and not item.get("alias"):
            item["alias"] = alias
            item["code"] = _ident(alias, key[2])
        if label and not item.get("label"):
            item["label"] = label

    for column in parsed.get("columns") or []:
        if column.get("aggregation"):
            continue
        for ref in column.get("refs") or []:
            resolved = resolve(ref)
            if role_of(resolved) == "fact":
                add(resolved, "select", _s(column.get("alias")),
                    _s(column.get("label")))

    # GROUP BY 中仅用于粒度的列不生成事实字段；字段必须来自 SELECT/WHERE/FILTER。
    # WHERE/FILTER 里的列只作为过滤条件，不自动生成非指标字段。

    for item in fields:
        key = (_s(item["table"][0]), _s(item["table"][1]), _s(item["column"]))
        uses = item.pop("usages", set()) | usage.get(key, set())
        if "join" in uses:
            item["role"] = "key"
        elif "filter" in uses:
            item["role"] = "filter"
        item["boolean"] = _is_boolean_column(parsed, item["column"])
    return fields


def _annotate_tables(parsed: dict, catalog: dict, fact_table: Any = None,
                     dimension_tables: Any = None) -> list[dict]:
    """表角色：工具参数覆盖 > 已登记配置 > FROM 启发式；JOIN 未登记保持 unknown。"""
    fact_overrides = _table_overrides(fact_table, "fact")
    dim_overrides = _table_overrides(dimension_tables, "dimension")
    override_role: dict[tuple, str] = {}
    override_fact_role: dict[tuple, str] = {}
    override_grain: dict[tuple, list] = {}
    for row in fact_overrides:
        key = (row["source_schema"], row["source_table"])
        override_role[key] = "fact"
        override_fact_role[key] = row["role"]
        if row["grain_keys"]:
            override_grain[key] = list(row["grain_keys"])
    for row in dim_overrides:
        key = (row["source_schema"], row["source_table"])
        override_role[key] = "dimension"
        if row["grain_keys"]:
            override_grain.setdefault(key, list(row["grain_keys"]))
    catalog_fact_role = {
        (_s(row.get("source_schema")), _s(row.get("source_table"))): _table_role(row)
        for row in catalog.get("fact_tables") or []}
    matched = ke_semantic_sql.match_tables(
        parsed, catalog.get("fact_table_keys") or set(),
        catalog.get("dimension_table_keys") or set())
    tables = []
    for table in matched.get("tables") or []:
        key = (table.get("schema") or "", table.get("table") or "")
        role = table.get("role") or "unknown"
        source = "catalog" if role != "unknown" else "unknown"
        if key in override_role:
            role, source = override_role[key], "override"
        elif role == "unknown" and _s(table.get("keyword")).lower() == "from":
            role, source = "fact", "from"
        elif role == "unknown":
            source = "join"
        item = dict(table, role=role, role_source=source)
        if role == "fact":
            item["fact_role"] = (override_fact_role.get(key)
                                 or catalog_fact_role.get(key) or "secondary")
        if key in override_grain:
            item["grain_keys"] = list(override_grain[key])
        tables.append(item)
    return tables


def _primary_fact_key(tables: list) -> list:
    """主事实表：参数 primary > FROM 表 > 第一张事实表。"""
    facts = [t for t in tables or [] if t.get("role") == "fact"]
    for table in facts:
        if table.get("role_source") == "override" and table.get("fact_role") == "primary":
            return list(table["table_key"])
    for table in facts:
        if _s(table.get("keyword")).lower() == "from":
            return list(table["table_key"])
    return list(facts[0]["table_key"]) if facts else []


def _analyze(parsed: dict, catalog: dict, fact_id: str = "",
             fact_table: Any = None, dimension_tables: Any = None,
             scenario_id: str = "") -> dict:
    """把扫描结果按表角色拆成：指标候选、事实字段候选、维度链接候选、告警。"""
    tables = _annotate_tables(parsed, catalog, fact_table, dimension_tables)
    matched = dict(parsed, tables=tables)
    role = {tuple(t["table_key"]): t["role"] for t in tables}
    alias_map = {t["alias"].lower(): (t["schema"], t["table"])
                 for t in tables if t["alias"]}
    usage: dict[tuple, set] = {}
    warnings: list[dict] = []

    def mark(key: tuple, use: str) -> None:
        usage.setdefault((_s(key[0]), _s(key[1]), _s(key[2])), set()).add(use)

    def resolve(ref: dict) -> tuple:
        key = alias_map.get(_s(ref.get("alias")).lower(), ("", ""))
        return key[0], key[1], _s(ref.get("column"))

    def role_of(key: tuple) -> str:
        return role.get((_s(key[0]), _s(key[1])), "unknown")

    links, join_warnings = _join_links(parsed, catalog, role_of, mark)
    warnings.extend(join_warnings)
    primary_key = _primary_fact_key(tables)
    fact_keys = [list(t["table_key"]) for t in tables if t["role"] == "fact"]
    table_grains = {tuple(t["table_key"]): list(t.get("grain_keys") or [])
                    for t in tables if t["role"] == "fact"}
    catalog_keys = set(catalog.get("fact_table_keys") or set())
    group_keys = _scenario_fact_grain_keys({"parsed": matched})
    for key, grain in table_grains.items():
        if not grain and key not in catalog_keys:
            table_grains[key] = list(group_keys)
    for table in tables:
        if table.get("role") == "fact":
            table["grain_keys"] = list(
                table_grains.get(tuple(table["table_key"])) or [])
    analysis_meta = {"primary_fact_table": primary_key, "fact_tables": fact_keys,
                     "table_grains": table_grains}

    metrics = []
    for column in parsed.get("columns") or []:
        if not column.get("aggregation"):
            continue
        refs = []
        for ref in column.get("refs") or []:
            resolved = resolve(ref)
            if resolved not in refs:
                refs.append(resolved)
        fact_refs = [r for r in refs if role_of(r) == "fact"]
        alias = _s(column.get("alias"))
        label = _s(column.get("label"))
        derived = column.get("expression_language") == "derived"
        expression = (_norm_expr(column.get("expression"),
                                 [t["alias"] for t in tables if t["alias"]])
                      if derived else "")
        code = _ident(alias) if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", alias) else ""
        if not code:
            name = label or alias
            if name:
                # 中文/非英文别名 → 稳定 code；同一名称跨场景得到同一 code。
                code = _stable_code("dm" if derived else "bm",
                                    name, expression if derived else "")
        if not code:
            code = _ident("%s_%s" % (column.get("aggregation") or "metric",
                                     column.get("index") or 0))
        source = _metric_source(column, fact_refs, role_of, catalog, fact_id,
                                analysis_meta)
        for ref in fact_refs:
            mark(ref, "select")
        metrics.append({
            "kind": "derived_metric" if derived else "base_metric",
            "index": column.get("index"), "alias": alias, "label": label,
            "auto_count": column.get("aggregation") in ("count", "count_distinct"),
            "code": code,
            "aggregation": ("count_distinct"
                            if column.get("aggregation") == "count"
                            and column.get("distinct")
                            else column.get("aggregation")),
            "arg": _s(column.get("arg")),
            "distinct": bool(column.get("distinct")),
            "expression": expression,
            "filter": _norm_filter(column.get("filter")),
            "source": source, "refs": [list(r) for r in refs],
            "scenario_ids": [scenario_id] if scenario_id else [],
        })

    measure_columns = _infer_measure_columns(
        parsed, role_of, resolve, primary_key)
    fields = _collect_fields(parsed, role_of, resolve, mark, usage)
    existing_field_cols = set()
    for field in fields:
        key = (_s(field["table"][0]).lower(),
               _s(field["table"][1]).lower(),
               _s(field["column"]).lower())
        existing_field_cols.add(key)
        measure = measure_columns.get(key)
        if measure:
            # One physical column can appear as a bare SELECT/GROUP BY field
            # and in an aggregate formula. Formula evidence wins: it is a
            # measure, not a descriptive field.
            field["semantic_role"] = "measure"
            field["measure_formula"] = _s(measure.get("formula"))
    # sum/avg/min/max source columns from all SELECT formulas (including
    # derived expressions) are measure fields; count row keys stay non-measure.
    for key, measure in measure_columns.items():
        if key in existing_field_cols:
            continue
        existing_field_cols.add(key)
        col = _s(measure.get("column"))
        name = _s(measure.get("label")) or col
        fields.append({
            "kind": "fact_field",
            "table": [key[0], key[1]], "column": col,
            "alias": col, "label": name, "code": _ident(col, col),
            "source": {"schema": key[0], "table": key[1], "column": col},
            "role": "display", "semantic_role": "measure",
            "data_type": "numeric", "boolean": False,
            "measure_formula": _s(measure.get("formula")),
            "scenario_ids": [scenario_id] if scenario_id else [],
        })
    for item in fields:
        link = _direct_link(catalog, item["column"])
        if link:
            links.append(link)

    mapped_dim_cols = {
        (_s(r.get("dimension_id")), _s(r.get("source_column")))
        for r in catalog["dimension_columns"]}
    for column in parsed.get("columns") or []:
        for ref in column.get("refs") or []:
            resolved = resolve(ref)
            if role_of(resolved) != "dimension":
                continue
            dimension_id = catalog["dimension_table_map"].get(
                (_s(resolved[0]), _s(resolved[1])), "")
            if dimension_id and (dimension_id, _s(resolved[2])) not in mapped_dim_cols:
                warnings.append({"kind": "dimension_column_unmapped",
                                 "dimension_id": dimension_id,
                                 "column": resolved[2]})

    for table in tables:
        if table["role"] == "unknown":
            warnings.append({"kind": "unknown_table", "table": table["table_key"],
                             "role_source": table.get("role_source")})

    return {
        "scenario_id": scenario_id,
        "parsed": matched, "tables": tables, "metrics": metrics, "fields": fields,
        "measure_columns": measure_columns,
        "dimension_links": _dedupe_links(links),
        "unknown": [c for c in parsed.get("columns") or []
                    if not c.get("aggregation") and not (c.get("refs") or [])],
        "warnings": _dedupe_warnings(warnings),
        "fact_tables": fact_keys,
        "dimension_tables": [list(t["table_key"]) for t in tables
                             if t["role"] == "dimension"],
        "primary_fact_table": primary_key,
        "table_grains": table_grains,
        "fact_table_overrides": _table_overrides(fact_table, "fact"),
        "declared_grain": [],
    }




# ---------------------------------------------------------------------------
# 目标事实解析 + 现有语义匹配
# ---------------------------------------------------------------------------
def _resolve_target(analysis: dict, catalog: dict, scenario_facts: list,
                    fact_id: str) -> tuple[dict, str]:
    if fact_id:
        fact = catalog["facts_by_id"].get(fact_id)
        return fact or {}, ("explicit" if fact else "explicit_missing")
    if len(scenario_facts) == 1:
        fid = _s(scenario_facts[0].get("fact_id"))
        fact = catalog["facts_by_id"].get(fid)
        if fact:
            return fact, "scenario_fact"
    sql_keys = {tuple(k) for k in analysis.get("fact_tables") or []}
    matches = []
    for fact in catalog["facts"]:
        keys = {(_s(t.get("source_schema")), _s(t.get("source_table")))
                for t in fact.get("tables") or []}
        primary = {(_s(t.get("source_schema")), _s(t.get("source_table")))
                   for t in fact.get("tables") or []
                   if _table_role(t) == "primary"}
        if not sql_keys or not sql_keys <= keys:
            continue
        if primary and not (primary & sql_keys):
            continue
        matches.append(fact)
    if len(matches) == 1:
        return matches[0], "fact_table"
    return {}, ("ambiguous" if matches else "create")


COVERAGE_THRESHOLD = 0.80
COVERAGE_CAP = 0.79
NAME_MATCH_FLOOR = 0.50


def _score_base_metric(cand: dict, metric: dict, maps: list) -> float:
    """基础指标相似度（0..1）。

    覆盖（>= COVERAGE_THRESHOLD）必须有正信号：物理来源列/表一致，或名称/描述
    相似度达到 NAME_MATCH_FLOOR；仅“同聚合 + 都无过滤”不能构成覆盖。
    """
    text = " ".join(_s(metric.get(k)) for k in ("code", "name", "description"))
    alias = cand.get("label") or cand.get("alias") or cand.get("code")
    sim = _sim(alias, text)
    score = 0.55 + 0.35 * sim
    source = cand.get("source") or {}
    same_agg = _s(metric.get("aggregation")) == _s(cand.get("aggregation"))
    count_like = _s(cand.get("aggregation")) in ("count", "count_distinct")

    def _same_source(mapping: dict) -> bool:
        if _s(mapping.get("source_schema")) != _s(source.get("schema")) \
                or _s(mapping.get("source_table")) != _s(source.get("table")):
            return False
        if count_like and same_agg:
            # count/count_distinct 的物理来源列不是口径的一部分（count(*) 无列）。
            return True
        return _s(mapping.get("source_column")) == _s(source.get("column"))

    physical = any(_same_source(mapping) for mapping in maps)
    if physical and same_agg:
        score = 0.99
    if physical:
        score = max(score, 0.8)
    if same_agg:
        if score < 0.99:
            score += 0.1
    elif "count_distinct" in (_s(metric.get("aggregation")),
                              _s(cand.get("aggregation"))):
        score -= 0.5
    else:
        score -= 0.25
    filters = [_s(metric.get("filter_expression"))]
    filters += [_s(m.get("expression")) for m in maps]
    filters = [f for f in filters if f]
    cand_filter = _s(cand.get("filter"))
    if cand_filter:
        score += 0.2 if any(_norm_filter(f) == cand_filter for f in filters) else -0.25
    elif filters:
        score -= 0.2
    else:
        score += 0.15
    score = min(1.0, max(0.0, score))
    # 覆盖护栏：无正信号时压到阈值以下，避免“结构相似”误吞新指标。
    if physical:
        if not same_agg:
            score = min(score, COVERAGE_CAP)
    elif maps:
        # 指标已有物理映射，但候选来源表/列不同 → 不是同一指标。
        score = min(score, COVERAGE_CAP)
    elif sim < NAME_MATCH_FLOOR:
        score = min(score, COVERAGE_CAP)
    return score


def _expr_key(value: Any) -> str:
    """派生指标口径键：去表别名前缀、cast、空白与运算符空格。"""
    text = re.sub(r"\b[a-z_][a-z0-9_]*\s*\.", "", _s(value), flags=re.I)
    return _norm_expr(text)


def _existing_code_conflict(kind: str, code: str, cand: dict,
                            fact_catalog: dict, source: dict,
                            expression: str = "") -> dict:
    """同 code 已存在但口径不同 → 冲突问题（阻断 apply），避免静默覆盖。"""
    metrics = ((fact_catalog.get("base_metrics") if kind == "base_metric"
                else fact_catalog.get("derived_metrics")) or [])
    existing = next((m for m in metrics if _s(m.get("code")) == code), None)
    if not existing:
        return {}
    existing_id = _s(existing.get("metric_id"))
    if kind == "derived_metric":
        if _expr_key(existing.get("expression")) == _expr_key(expression):
            return {}
        proposed = _expr_key(expression)
        current = _expr_key(existing.get("expression"))
    else:
        maps = ((fact_catalog.get("by_semantic") or {}).get((kind, existing_id))
                or [])
        same = (_s(existing.get("aggregation")) == _s(cand.get("aggregation"))
                and _norm_filter(existing.get("filter_expression"))
                == _norm_filter(cand.get("filter")))
        count_like = _s(cand.get("aggregation")) in ("count", "count_distinct")
        if same and maps and not count_like:
            same = any(_s(m.get("source_schema")) == _s(source.get("schema"))
                       and _s(m.get("source_table")) == _s(source.get("table"))
                       and _s(m.get("source_column")) == _s(source.get("column"))
                       for m in maps)
        if same:
            return {}
        proposed = "%s|%s|%s" % (_s(cand.get("aggregation")),
                                 _s(source.get("column")),
                                 _norm_filter(cand.get("filter")))
        current = "%s|%s|%s" % (_s(existing.get("aggregation")),
                                "|".join(_s(m.get("source_column")) for m in maps),
                                _norm_filter(existing.get("filter_expression")))
    return {
        "kind": "metric_conflict", "target": "metric:%s" % code, "code": code,
        "existing_metric_id": existing_id,
        "existing": {"code": _s(existing.get("code")),
                     "name": _s(existing.get("name")),
                     "formula": current},
        "proposed": {"code": code, "name": _s(cand.get("label")
                                             or cand.get("alias") or code),
                     "formula": proposed},
        "blocking": True,
        "prompt": "指标 code 已存在但口径不同；请改 code 或确认覆盖，不静默覆盖",
    }


def _score_derived_metric(cand: dict, metric: dict) -> float:
    """派生指标相似度（0..1）。

    只有归一后表达式一致才算覆盖；名称相似度只用于排序，不能跨过覆盖阈值。
    """
    text = " ".join(_s(metric.get(k)) for k in ("code", "name", "description"))
    alias = cand.get("label") or cand.get("alias") or cand.get("code")
    cand_expr = _expr_key(cand.get("expression"))
    metric_expr = _expr_key(metric.get("expression"))
    if cand_expr and cand_expr == metric_expr:
        return 0.99
    return min(COVERAGE_CAP, 0.30 + 0.55 * _sim(alias, text))


def _match_metric(cand: dict, fact_catalog: dict) -> tuple[dict, float]:
    best, best_score = {}, 0.0
    if cand.get("kind") == "derived_metric":
        for metric in fact_catalog["derived_metrics"]:
            score = _score_derived_metric(cand, metric)
            if score > best_score:
                best, best_score = metric, score
        return best, best_score
    for metric in fact_catalog["base_metrics"]:
        maps = fact_catalog["by_semantic"].get(
            ("base_metric", _s(metric.get("metric_id"))), [])
        score = _score_base_metric(cand, metric, maps)
        if score > best_score:
            best, best_score = metric, score
    return best, best_score


def _match_field(cand: dict, fact_catalog: dict,
                 catalog: dict) -> tuple[dict, str, float]:
    for field in fact_catalog["fact_fields"]:
        maps = fact_catalog["by_semantic"].get(
            ("non_metric_field", _s(field.get("field_id"))), [])
        if any(_s(m.get("source_schema")) == _s(cand["table"][0])
               and _s(m.get("source_table")) == _s(cand["table"][1])
               and _s(m.get("source_column")) == _s(cand.get("column"))
               for m in maps):
            return field, "field", 0.99
        if _norm(field.get("code")) == _norm(cand.get("column")):
            return field, "field", 0.95
    for fd in fact_catalog["fact_dimensions"]:
        dim = catalog["dimensions_by_id"].get(_s(fd.get("dimension_id"))) or {}
        if _s(fd.get("join_type")) != "none":
            continue
        if _norm(fd.get("fact_key") or dim.get("member_key")) == \
                _norm(cand.get("column")):
            return {"dimension_id": fd.get("dimension_id")}, "dimension", 0.9
    return {}, "", 0.0


def _match_dimension_link(link: dict, fact_catalog: dict) -> bool:
    for fd in fact_catalog["fact_dimensions"]:
        if _s(fd.get("dimension_id")) != _s(link.get("dimension_id")):
            continue
        if _s(fd.get("fact_key")) == _s(link.get("fact_key")) \
                and _s(fd.get("dimension_key")) == _s(link.get("dimension_key")):
            return True
    return False


def _grain_keys(value):
    return [x.strip().lower() for x in re.split(r"[+,]", _s(value)) if x.strip()]

def _fact_grain_keys(catalog, fact):
    primary = _fact_primary_table(fact)
    keys = [_s(x).strip().lower() for x in (primary or {}).get("grain_keys") or [] if _s(x).strip()]
    return keys or _grain_keys((fact or {}).get("grain"))


def _scenario_fact_grain_keys(analysis):
    """场景 SQL 的 GROUP BY 列中，属于事实表（或无法判定为维度）的列。"""
    tables = (analysis.get("parsed") or {}).get("tables") or []
    role = {tuple(t["table_key"]): t.get("role") for t in tables}
    alias_map = {_s(t.get("alias")).lower(): tuple(t["table_key"])
                 for t in tables if t.get("alias")}
    keys = []
    for group in (analysis.get("parsed") or {}).get("group_by") or []:
        for ref in group.get("refs") or []:
            col = _s(ref.get("column")).strip().lower()
            if not col:
                continue
            key = alias_map.get(_s(ref.get("alias")).lower())
            if key and role.get(key) == "dimension":
                continue
            if col not in keys:
                keys.append(col)
    return keys

def _scenario_grain_keys(analysis):
    keys = []
    for group in (analysis.get("parsed") or {}).get("group_by") or []:
        for ref in group.get("refs") or []:
            col = _s(ref.get("column")).strip().lower()
            if col and col not in keys:
                keys.append(col)
    return keys

def _declared_grain(sql):
    match = re.search(r"(?im)^\s*--\s*grain\s*:\s*(.+)$", _s(sql))
    if not match:
        return []
    return [x.strip().lower() for x in re.split(r"[,+]", match.group(1)) if x.strip()]


def _grain_relation(scenario_keys, fact_keys):
    s, f = set(scenario_keys), set(fact_keys)
    if s == f:
        return "exact"
    if s and s < f:
        return "fact_contains"
    if f and f < s:
        return "scenario_contains"
    if s & f:
        return "partial"
    return "none"
def _fact_identity(scenario: dict, analysis: dict, answers: dict,
                   explicit_fact_id: str = "") -> dict:
    """主事实表 → code/id；名称/粒度按 answers → 场景名 → SQL 声明/GROUP BY → 兜底。"""
    primary = {}
    tables = (analysis.get("parsed") or {}).get("tables") or []
    primary_key = list(analysis.get("primary_fact_table") or [])
    for table in tables:
        if list(table.get("table_key") or []) == primary_key:
            primary = table
            break
    if not primary:
        for table in tables:
            if table.get("role") == "fact":
                primary = table
                break
    table = _s(primary.get("table"))
    code = re.sub(r"_(fact|facts|view)$", "", table, flags=re.I) or table
    code = _ident(code, "fact")
    fact_answers = (answers or {}).get("fact") or {}
    declared = [x for x in analysis.get("declared_grain") or [] if _s(x).strip()]
    grain_cols = _scenario_fact_grain_keys(analysis)
    grain = (_s(fact_answers.get("grain"))
             or " + ".join(declared or grain_cols) or "row")
    code = _s(fact_answers.get("code")) or code
    name = (_s(fact_answers.get("name")) or _s((scenario or {}).get("name"))
            or table)
    fact_id = (_s(fact_answers.get("fact_id")) or _s(explicit_fact_id)
               or ("fact_" + code))
    description = _s(fact_answers.get("description"))
    if not description:
        description = "一行代表一条 %s 记录；粒度为 %s。" % (name, grain)
    return {
        "fact_id": fact_id,
        "code": code,
        "name": name,
        "grain": grain,
        "description": description,
        "primary_table": [primary.get("schema"), primary.get("table")]
        if primary else [],
    }

def _merge_analyses(parts: list[dict]) -> dict:
    """多场景合并：指标按（名称+口径）去重，字段按物理列去重，表/维度链接取并集。"""
    merged = {
        "scenario_id": "", "parsed": {"group_by": [], "tables": []},
        "tables": [], "metrics": [], "fields": [], "dimension_links": [],
        "measure_columns": {},
        "unknown": [], "warnings": [], "fact_tables": [], "dimension_tables": [],
        "primary_fact_table": [], "table_grains": {}, "fact_table_overrides": [],
        "declared_grain": [], "grain_payload": {},
    }
    table_index: dict[tuple, dict] = {}
    metric_index: dict[tuple, dict] = {}
    field_index: dict[tuple, dict] = {}
    for part in parts or []:
        for table in part.get("tables") or []:
            key = tuple(table.get("table_key") or [])
            if key not in table_index:
                table_index[key] = table
                merged["tables"].append(table)
            else:
                item = table_index[key]
                if item.get("role") == "unknown" and table.get("role") != "unknown":
                    item.update(table)
                elif item.get("role") != table.get("role") \
                        and "unknown" not in (item.get("role"), table.get("role")):
                    merged["warnings"].append({"kind": "table_role_conflict",
                                               "table": list(key),
                                               "roles": [item.get("role"), table.get("role")]})
        merged["fact_table_overrides"].extend(part.get("fact_table_overrides") or [])
        for metric in part.get("metrics") or []:
            key = _metric_identity(metric)
            if key in metric_index:
                item = metric_index[key]
                item["scenario_ids"] = list(dict.fromkeys(
                    (item.get("scenario_ids") or []) + (metric.get("scenario_ids") or [])))
                for field_name in ("label", "alias"):
                    if not _s(item.get(field_name)) and _s(metric.get(field_name)):
                        item[field_name] = metric[field_name]
                continue
            item = dict(metric, scenario_ids=list(metric.get("scenario_ids") or []))
            metric_index[key] = item
            merged["metrics"].append(item)
        for field in part.get("fields") or []:
            key = (tuple(field.get("table") or []), _s(field.get("column")))
            existing = field_index.get(key)
            if not existing:
                item = dict(field, scenario_ids=list(field.get("scenario_ids") or []))
                field_index[key] = item
                merged["fields"].append(item)
                continue
            existing["scenario_ids"] = list(dict.fromkeys(
                (existing.get("scenario_ids") or []) + (field.get("scenario_ids") or [])))
            if not _s(existing.get("label")) and _s(field.get("label")):
                existing["label"] = field["label"]
            if field.get("boolean"):
                existing["boolean"] = True
            if _s(existing.get("role")) in ("", "display") \
                    and _s(field.get("role")) not in ("", "display"):
                existing["role"] = field["role"]
            if field.get("semantic_role") == "measure":
                existing["semantic_role"] = "measure"
                if _s(field.get("measure_formula")):
                    existing["measure_formula"] = field["measure_formula"]
        for key, measure in (part.get("measure_columns") or {}).items():
            merged["measure_columns"].setdefault(key, measure)
        merged["dimension_links"].extend(part.get("dimension_links") or [])
        merged["unknown"].extend(part.get("unknown") or [])
        merged["warnings"].extend(part.get("warnings") or [])
        seen = {json.dumps(g, sort_keys=True, ensure_ascii=False)
                for g in merged["parsed"]["group_by"]}
        for group in (part.get("parsed") or {}).get("group_by") or []:
            text = json.dumps(group, sort_keys=True, ensure_ascii=False)
            if text not in seen:
                merged["parsed"]["group_by"].append(group)
                seen.add(text)
        for grain in part.get("declared_grain") or []:
            if grain not in merged["declared_grain"]:
                merged["declared_grain"].append(grain)
    merged["parsed"]["tables"] = merged["tables"]
    merged["fact_tables"] = [list(t["table_key"]) for t in merged["tables"]
                             if t.get("role") == "fact"]
    merged["dimension_tables"] = [list(t["table_key"]) for t in merged["tables"]
                                  if t.get("role") == "dimension"]
    merged["table_grains"] = {tuple(t["table_key"]): list(t.get("grain_keys") or [])
                              for t in merged["tables"] if t.get("role") == "fact"}
    if merged["fact_tables"]:
        merged["primary_fact_table"] = (_primary_fact_key(merged["tables"])
                                        or merged["fact_tables"][0])
    merged["dimension_links"] = _dedupe_links(merged["dimension_links"])
    merged["warnings"] = _dedupe_warnings(merged["warnings"])
    seen_override, overrides = set(), []
    for row in merged["fact_table_overrides"]:
        key = (row.get("source_schema"), row.get("source_table"), row.get("role"))
        if key in seen_override:
            continue
        seen_override.add(key)
        overrides.append(row)
    merged["fact_table_overrides"] = overrides
    return merged




def _metric_conflicts(metrics: list[dict]) -> list[dict]:
    """同一名称对应不同口径 → 冲突问题（阻断 apply），不静默覆盖。"""
    groups: dict[str, list[dict]] = {}
    for cand in metrics or []:
        label = _s(cand.get("label") or cand.get("alias") or cand.get("code"))
        if label:
            groups.setdefault(_norm(label), []).append(cand)
    conflicts = []
    for key, items in groups.items():
        if len({_metric_formula_key(c) for c in items}) <= 1:
            continue
        conflicts.append({
            "kind": "metric_conflict", "target": "metric:%s" % key,
            "label": _s(items[0].get("label") or items[0].get("alias") or key),
            "codes": sorted({_s(c.get("code")) for c in items}),
            "expressions": sorted({_s(c.get("expression")) for c in items
                                   if _s(c.get("expression"))}),
            "filters": sorted({_s(c.get("filter")) for c in items if _s(c.get("filter"))}),
            "scenarios": sorted({sid for c in items for sid in c.get("scenario_ids") or []}),
            "blocking": True,
            "prompt": "同名指标对应多个口径；请确认指标 code 或拆分命名，不覆盖已有定义",
        })
    return conflicts


def _batch_grain(parts: list[dict], catalog: dict, target: dict,
                 fact_catalog: dict) -> dict:
    """批量场景逐条判定粒度；任一不兼容即阻断，不用合并列集合误判。"""
    fact_grain = _fact_grain_keys(catalog, target) if target else []
    known_fields = {_s(f.get("code")).lower()
                    for f in (fact_catalog or {}).get("fact_fields") or []}
    known_fields |= {_s(m.get("source_column")).lower()
                     for m in (fact_catalog or {}).get("mappings") or []}
    per, union, ok = [], [], True
    relation = "new" if not target else "exact"
    for part in parts or []:
        sid = _s(part.get("scenario_id"))
        declared = [x for x in part.get("declared_grain") or [] if _s(x).strip()]
        keys = declared or _scenario_fact_grain_keys(part)
        if target and not declared:
            keys = [x for x in keys if x in fact_grain or x not in known_fields]
        for grain in declared or keys:
            if grain not in union:
                union.append(grain)
        if not target:
            rel, item_ok = "new", True
        elif declared:
            rel = _grain_relation(keys, fact_grain)
            item_ok = rel in ("exact", "fact_contains")
        else:
            # 与单场景一致：没有 `-- grain:` 声明时，GROUP BY 可能是维度列/派生列，
            # 只记录关系（unknown），不误判为阻断。
            rel = ("exact" if set(keys) == set(fact_grain)
                   else ("fact_contains" if set(keys) <= set(fact_grain)
                         else "unknown"))
            item_ok = True
        per.append({"scenario_id": sid, "scenario_grain": keys,
                    "relation": rel, "compatible": item_ok})
        if not item_ok:
            ok, relation = False, rel
        elif ok and relation in ("new", "exact") and rel != "exact":
            relation = rel
    return {"scenario": union, "fact": fact_grain, "relation": relation,
            "compatible": ok, "per_scenario": per}


# ---------------------------------------------------------------------------
# 计划：差异分析
# ---------------------------------------------------------------------------
def _match_existing(analysis: dict, catalog: dict, fact_catalog: dict) -> dict:
    """把 SQL 候选与现有语义层比对；返回 covered / missing / 维度链接。"""
    covered = {"base_metrics": [], "derived_metrics": [], "fact_fields": [],
               "dimensions": []}
    missing = {"base_metrics": [], "derived_metrics": [], "fact_fields": [],
               "dimensions": []}
    threshold = COVERAGE_THRESHOLD
    for cand in analysis.get("metrics") or []:
        metric, score = _match_metric(cand, fact_catalog)
        item = dict(cand, score=round(score, 3))
        bucket = ("derived_metrics" if cand.get("kind") == "derived_metric"
                  else "base_metrics")
        if metric and score >= threshold:
            covered[bucket].append({
                "id": metric.get("metric_id"), "code": metric.get("code"),
                "name": metric.get("name"), "score": round(score, 3),
                "input": cand.get("label") or cand.get("alias") or cand.get("code"),
            })
        else:
            missing[bucket].append(item)
    for cand in analysis.get("fields") or []:
        field, matched_as, score = _match_field(cand, fact_catalog, catalog)
        direct = _direct_link(catalog, _s(cand.get("column")))
        if field:
            covered["fact_fields"].append({
                "id": field.get("field_id"), "code": field.get("code"),
                "name": field.get("name"), "matched_as": matched_as,
                "score": round(score, 3), "input": cand.get("column"),
            })
            continue
        if direct:
            if direct not in analysis["dimension_links"]:
                analysis["dimension_links"].append(direct)
            covered["fact_fields"].append({
                "id": direct["dimension_id"], "code": cand.get("column"),
                "name": cand.get("column"), "matched_as": "dimension",
                "score": 0.9, "input": cand.get("column"),
            })
            # 直接维度列仍保留事实字段（如果有），继续走 missing
        missing["fact_fields"].append(dict(cand, score=round(score, 3)))
    for link in analysis.get("dimension_links") or []:
        if _match_dimension_link(link, fact_catalog):
            dim = catalog["dimensions_by_id"].get(link["dimension_id"]) or {}
            covered["dimensions"].append({
                "dimension_id": link["dimension_id"],
                "dimension_name": dim.get("name"), "fact_key": link["fact_key"],
                "dimension_key": link["dimension_key"]})
        else:
            missing["dimensions"].append(link)
    return {"covered": covered, "missing": missing}


def _label_match(answers: dict, *keys) -> tuple[str, str]:
    """返回 `(主名称, 命中的 key)`；用于回报哪些 labels 真正被消费。"""
    labels = (answers or {}).get("labels") or {}
    for key in keys:
        if key and labels.get(key):
            return _s(labels[key]), _s(key)
    return "", ""


def _label(answers: dict, *keys) -> str:
    return _label_match(answers, *keys)[0]


def _first_label(sql_label: Any, answer_label: Any, *fallbacks: Any) -> str:
    """SQL 中文别名优先；SQL 为空或非中文时才用 answers/alias/列名兜底。

    覆盖 `sql_label` 为空、英文（非中文）和中文三种情况；`answers` 只补名称缺口，
    不覆盖 SQL 已给出的中文语义。
    """
    sql_text = _s(sql_label).strip()
    answer_text = _s(answer_label).strip()
    if _has_cjk(sql_text):
        return sql_text
    if answer_text:
        return answer_text
    for value in (sql_text,) + fallbacks:
        text = _s(value).strip()
        if text:
            return text
    return ""


def _enum_answer(answers: dict, *keys) -> dict:
    enums = (answers or {}).get("enums") or {}
    for key in keys:
        value = enums.get(key)
        if isinstance(value, dict) and value:
            return value
    return {}


def _field_answer(answers: dict, column: str) -> dict:
    return ((answers or {}).get("fields") or {}).get(column) or {}


def _explicit_field_roles(answers: Any) -> dict:
    """`supplements.fields[column|code].semantic_role`：显式角色，优先级最高。"""
    fields = (answers or {}).get("fields") or {}
    out: dict[str, str] = {}
    if not isinstance(fields, dict):
        return out
    for key, value in fields.items():
        if not isinstance(value, dict):
            continue
        role = _s(value.get("semantic_role")).strip().lower()
        name = _s(key).strip().lower()
        if name and role in SEMANTIC_ROLES:
            out[name] = role
    return out


def _synonym_list(value: Any) -> list[str]:
    """synonyms 可能是 jsonb list 或 JSON 字符串；归一成去重字符串列表。"""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        try:
            value = json.loads(text)
        except Exception:  # noqa: BLE001  非 JSON：按单个同义词处理
            value = [text]
    if not isinstance(value, (list, tuple)):
        return []
    out: list[str] = []
    for item in value:
        text = _s(item).strip()
        if text and text not in out:
            out.append(text)
    return out


def _with_aliases(answers: Any, values: list[str], *keys: Any) -> list[str]:
    """把 `aliases`/`synonyms` supplement 追加到候选对象的 synonyms。"""
    out = _synonyms(*values)
    alias_map = _alias_map(answers)
    for key in keys:
        for text in alias_map.get(_s(key), []) or []:
            if text not in out:
                out.append(text)
    return out


def _label_report(answers: Any, used: set, matched: dict | None,
                  fact_catalog: dict | None) -> tuple[list, list]:
    """回报 labels 是否真正写进动作：避免 `applied:false` 被误解为已写入。"""
    labels = (answers or {}).get("labels") or {}
    comments = (answers or {}).get("field_comments") or {}
    sql_names: set[str] = set()
    for kind in ("base_metrics", "derived_metrics", "fact_fields"):
        for cand in ((matched or {}).get("missing") or {}).get(kind) or []:
            for value in (cand.get("code"), cand.get("alias"),
                          cand.get("label"), cand.get("column")):
                text = _s(value).strip()
                if text:
                    sql_names.add(text)
    existing_names: set[str] = set()
    for item in (fact_catalog or {}).get("fact_fields") or []:
        existing_names.update(_s(item.get(k)).strip()
                              for k in ("code", "name") if _s(item.get(k)).strip())
    for kind in ("base_metrics", "derived_metrics"):
        for item in (fact_catalog or {}).get(kind) or []:
            existing_names.update(_s(item.get(k)).strip()
                                  for k in ("code", "name")
                                  if _s(item.get(k)).strip())
    for mapping in (fact_catalog or {}).get("mappings") or []:
        if _s(mapping.get("source_column")).strip():
            existing_names.add(_s(mapping.get("source_column")).strip())
    applied, unapplied = [], []
    for key in labels:
        if key in used or key in comments:
            applied.append(key)
            continue
        if key in sql_names:
            reason = "sql_alias_preferred"
        elif key in existing_names:
            reason = "existing_object_unchanged"
        else:
            reason = "no_matching_object"
        unapplied.append({"key": key, "label": _s(labels[key]), "reason": reason})
    return applied, unapplied


def _metric_answer(answers: dict, code: str) -> dict:
    return ((answers or {}).get("metrics") or {}).get(code) or {}


def _existing_id(table: str, fact_id: str, code: str, id_col: str) -> str:
    row = _one("SELECT %s AS id FROM %s WHERE fact_id=%s AND code=%s LIMIT 1"
               % (id_col, table, _q(fact_id), _q(code)))
    return _s(row.get("id"))


def _existing_mapping_id(binding_id: str, semantic_kind: str,
                         semantic_id: str) -> str:
    row = _one(
        "SELECT mapping_id AS id FROM analytics.field_mapping "
        " WHERE binding_id=%s AND semantic_kind=%s AND semantic_id=%s LIMIT 1"
        % (_q(binding_id), _q(semantic_kind), _q(semantic_id)))
    return _s(row.get("id"))


def _binding_id_exists(binding_id: str) -> bool:
    return bool(_one("SELECT binding_id AS id FROM analytics.binding "
                     "WHERE binding_id=%s" % _q(binding_id)))


def _table_grain(catalog: dict, key: tuple) -> list:
    for table in catalog["fact_tables"]:
        if (_s(table.get("source_schema")),
                _s(table.get("source_table"))) == tuple(key):
            return table.get("grain_keys") or []
    return []


def _fixed_source(cand: dict, fact_tables: list, primary_key: list,
                  catalog: dict, analysis: dict | None = None) -> dict:
    source = dict(cand.get("source") or {})
    key = (_s(source.get("schema")), _s(source.get("table")))
    keys = [tuple(k) for k in fact_tables]
    if key not in keys:
        key = tuple(primary_key) if primary_key else (keys[0] if keys else ("", ""))
        source = {"schema": key[0], "table": key[1],
                  "column": _s(source.get("column"))}
    column = _s(source.get("column"))
    if column in ("", "*"):
        grain = _table_grain(catalog, key) or _analysis_table_grain(analysis or {}, key)
        column = _s(grain[-1]) if grain else "*"
    return {"schema": key[0], "table": key[1], "column": column}


def _enum_hint(text: str) -> dict:
    """从列别名里读一次性的布尔枚举语义，如 `执行结果（true=成功，false=失败）`。"""
    found: dict[str, str] = {}
    for match in re.finditer(
            r"\b(true|false)\s*[=:：]\s*([^,，;；、/|()（）]+)", _s(text), re.I):
        value = match.group(2).strip(" \"'`")
        if value:
            found[match.group(1).lower()] = value
    return found if len(found) == 2 else {}


def _strip_enum_hint(text: str) -> str:
    """去掉列别名里的枚举说明括号，保留可读名称。"""
    cleaned = re.sub(r"[（(][^（）()]*\b(?:true|false)\b[^（）()]*[）)]", "",
                     _s(text), flags=re.I).strip()
    return cleaned or _s(text)


def _label_question(kind: str, code: str, alias: str) -> dict:
    """缺中文名：只做可选补充，不阻断；SQL alias/列名/物理值已经是兜底名称。"""
    return {"kind": "label", "semantic_kind": kind, "code": code,
            "target": "%s:%s" % (kind, code),
            "prompt": "可选补充：「%s」的中文含义；缺省用 SQL alias/列名兜底，不阻断"
                      % (alias or code),
            "blocking": False}


def _qid(kind: str, target: str = "", extra: str = "") -> str:
    """Stable question id; independent of dict order and plan retries."""
    raw = "|".join((_s(kind), _s(target), _s(extra)))
    return "q_%s_%s" % (_ident(kind), hashlib.sha1(
        raw.encode("utf-8")).hexdigest()[:8])


def _question_options(question: dict) -> list[dict]:
    """Machine-readable options for deterministic blocking questions."""
    kind = _s(question.get("kind"))
    if kind == "fact_selection":
        options = []
        for candidate in question.get("candidates") or []:
            fact_id = _s(candidate.get("fact_id"))
            if fact_id:
                options.append({
                    "id": "select:%s" % fact_id, "action": "select",
                    "label": _s(candidate.get("name")) or fact_id,
                    "value": {"fact_id": fact_id},
                })
        options += [
            {"id": "create", "action": "create",
             "value": {"proposed_grain": question.get("proposed_grain") or []}},
            {"id": "reject", "action": "reject"},
        ]
        return options
    if kind in ("fact_creation", "fact_creation_required"):
        return [
            {"id": "create", "action": "create",
             "value": {"proposed_grain": question.get("proposed_grain") or []}},
            {"id": "reject", "action": "reject"},
        ]
    if kind == "metric_conflict":
        return [
            {"id": "keep_existing", "action": "keep_existing"},
            {"id": "reject", "action": "reject"},
        ]
    if kind == "fact_field_update":
        return [
            {"id": "keep_existing", "action": "keep_existing"},
            {"id": "apply_description", "action": "apply_description"},
            {"id": "reject", "action": "reject"},
        ]
    if kind == "fact_field_remove":
        return [
            {"id": "keep", "action": "keep"},
            {"id": "deactivate", "action": "deactivate"},
            {"id": "reject", "action": "reject"},
        ]
    if kind == "fact_field_role":
        return [
            {"id": "keep_existing", "action": "keep_existing"},
            {"id": "apply_role", "action": "apply_role"},
            {"id": "reject", "action": "reject"},
        ]
    if kind == "field_comment":
        # Non-blocking prompt: provide field_comments in the next plan, or ignore.
        return [{"id": "ignore", "action": "ignore"}]
    return [{"id": "reject", "action": "reject"}]


def _decorate_questions(items: list[dict]) -> list[dict]:
    """Add stable id/options/status; id is stable across repeated plans."""
    out = []
    for item in items or []:
        q = dict(item)
        qid = _s(q.get("id")) or _qid(
            _s(q.get("kind")), _s(q.get("target") or q.get("code")),
            _s(q.get("semantic_kind")))
        q["id"] = qid
        q.setdefault("status", "open")
        q.setdefault("options", _question_options(q))
        if not q.get("blocking") and not any(
                _s(o.get("id")) == "ignore" for o in q["options"]):
            q["options"].append({"id": "ignore", "action": "ignore"})
        q.setdefault("answer_schema", {"option": "string", "reason": "string?"})
        out.append(q)
    return out


def _decision_choice(decisions: dict, qid: str) -> tuple[str, dict]:
    decision = (decisions or {}).get(qid) or {}
    if isinstance(decision, str):
        return decision.strip(), {}
    if not isinstance(decision, dict):
        return "", {}
    option = _s(decision.get("option") or decision.get("action")).strip()
    value = decision.get("value") if isinstance(decision.get("value"), dict) else {}
    if option == "select" and not _s(value.get("fact_id")):
        fact_id = _s(decision.get("fact_id"))
        if fact_id:
            value = dict(value, fact_id=fact_id)
    return option, value


def _fact_actions(scenario: dict, catalog: dict, analysis: dict, target: dict,
                  target_source: str, fact_catalog: dict, answers: dict,
                  scenarios: list | None = None, explicit_fact_id: str = "",
                  grain_payload: dict | None = None,
                  decisions: dict | None = None,
                  synthetic: bool = False) -> dict:
    """事实 / 事实表 / binding 的动作与问题（指标/字段在 `_metric_actions`）。"""
    actions: list[dict] = []
    questions: list[dict] = []
    suggestions: list[dict] = []
    blocking: list[dict] = []
    scenario_list = [s for s in (scenarios or [scenario]) if s]
    # 先消费“粒度不兼容 -> 新建事实”的确定性决定；reject 留给 plan_core 阻断。
    grain_decision, _grain_value = _decision_choice(
        decisions or {}, _qid("fact_creation_required", "fact:create"))
    if target and grain_decision == "create":
        target, target_source = None, "create"
    identity = _fact_identity(scenario, analysis, answers, explicit_fact_id)
    if target:
        identity.update({
            "fact_id": _s(target.get("fact_id")), "code": _s(target.get("code")),
            "name": _s(target.get("name")), "grain": _s(target.get("grain")),
            "description": _s(target.get("description")),
        })
    declared = analysis.get("declared_grain") or []
    scenario_grain = declared or _scenario_grain_keys(analysis)
    fact_grain = _fact_grain_keys(catalog, target) if target else []
    if target and not declared:
        known_fields = {_s(f.get("code")).lower() for f in fact_catalog.get("fact_fields") or []}
        known_fields |= {_s(m.get("source_column")).lower() for m in fact_catalog.get("mappings") or []}
        scenario_grain = [x for x in scenario_grain
                          if x in fact_grain or x not in known_fields]
    if grain_payload:
        grain_payload = dict(grain_payload)
        scenario_grain = grain_payload.get("scenario") or scenario_grain
        fact_grain = grain_payload.get("fact") or fact_grain
        grain_relation = _s(grain_payload.get("relation")) or "new"
        grain_ok = bool(grain_payload.get("compatible", True))
    else:
        if target and not declared:
            grain_relation = "exact" if set(scenario_grain) == set(fact_grain) else (
                "fact_contains" if set(scenario_grain) <= set(fact_grain) else "unknown")
            grain_ok = True
        else:
            grain_relation = _grain_relation(scenario_grain, fact_grain) if target else "new"
            grain_ok = (not target) or grain_relation in ("exact", "fact_contains")
        grain_payload = {"scenario": scenario_grain, "fact": fact_grain,
                         "relation": grain_relation, "compatible": grain_ok}
    fact_answers = (answers or {}).get("fact") or {}
    if target and not grain_ok:
        mismatches = [x for x in grain_payload.get("per_scenario") or []
                      if not x.get("compatible")]
        mismatch = {"kind": "scenario_grain_mismatch",
                    "scenario_grain": scenario_grain,
                    "fact_grain": fact_grain, "relation": grain_relation}
        if mismatches:
            mismatch["scenarios"] = mismatches
        blocking.append(mismatch)
        questions.append({"kind": "fact_creation_required", "target": "fact:create",
                          "proposed_grain": scenario_grain, "blocking": True,
                          "prompt": "场景粒度与事实粒度不兼容；是否新建事实对象？"})
    if not target:
        # 事实名/粒度有稳定兜底（场景名/表名 + -- grain/GROUP BY/row）即可 bootstrap。
        # 中文名缺失只是非阻断补充，不能因为英文场景名/表名把新建事实卡住。
        bootstrap_ready = bool(identity["name"])
        if target_source in ("", "create"):
            if not bootstrap_ready:
                questions.append({"kind": "fact_creation", "target": "fact:create",
                                  "proposed_grain": scenario_grain, "blocking": True,
                                  "prompt": "没有匹配的事实对象；是否按场景粒度新建？"})
            else:
                suggestions.append({"kind": "fact_bootstrap", "target": "fact:create",
                                    "proposed_name": identity["name"],
                                    "proposed_grain": identity["grain"], "blocking": False,
                                    "prompt": "未匹配事实对象；按场景名与声明粒度新建，confirm apply 即执行"})
    if target_source == "explicit_missing":
        blocking.append({"kind": "fact_not_found", "fact_id": identity["fact_id"]})
    if target_source == "ambiguous":
        blocking.append({"kind": "fact_ambiguous",
                         "hint": "多个事实匹配 SQL；请让用户选择或传 fact_id"})
        questions.append({
            "kind": "fact_selection", "target": "fact:selection",
            "candidates": [{"fact_id": f.get("fact_id"), "name": f.get("name"),
                            "tables": [[t.get("source_schema"), t.get("source_table")]
                                       for t in f.get("tables") or []]}
                           for f in catalog["facts"]],
            "blocking": True,
            "prompt": "SQL 可匹配多个事实对象，请选择目标事实",
        })
    fact_id, fact_code = identity["fact_id"], identity["code"]
    fact_tables = [tuple(k) for k in analysis.get("fact_tables") or []]
    if not fact_tables:
        fact_tables = [(row["source_schema"], row["source_table"])
                       for row in analysis.get("fact_table_overrides") or []]
    if not target and not fact_tables:
        blocking.append({"kind": "no_fact_table",
                         "hint": "SQL 中没有可识别的事实表；请传 fact_table 参数或检查 FROM/JOIN"})

    existing_keys = {(_s(t.get("source_schema")), _s(t.get("source_table")))
                     for t in (target or {}).get("tables") or []}
    primary_key = list(analysis.get("primary_fact_table") or [])
    if tuple(primary_key) not in fact_tables:
        primary_key = list(fact_tables[0]) if fact_tables else []
    plan_fact = {
        "fact_id": fact_id, "code": fact_code,
        "name": identity["name"], "grain": identity["grain"],
        "description": identity["description"], "create": not bool(target),
        "fact_tables": [], "binding": {}, "bindings": [], "base_metrics": [],
        "derived_metrics": [], "fact_fields": [], "field_mappings": [],
        "enum_mappings": [], "fact_dimensions": [], "scenario_fact": {},
        "grain_payload": grain_payload,
    }

    if not target and target_source != "ambiguous":
        if not _has_cjk(identity["name"]):
            suggestions.append({
                "kind": "fact_label", "target": "fact:name", "code": fact_code,
                "prompt": "可选补充：新事实对象的中文名称；缺省用场景名/表名兜底，不阻断",
                "blocking": False})
        if _one("SELECT fact_id AS id FROM analytics.fact WHERE fact_id=%s"
                % _q(fact_id)):
            blocking.append({"kind": "fact_id_exists", "fact_id": fact_id})
        plan_fact["fact"] = {
            "fact_id": fact_id, "code": fact_code, "name": identity["name"],
            "description": identity["description"], "grain": identity["grain"],
        }
        actions.append({"kind": "fact_create", "id": fact_id,
                        "data": plan_fact["fact"]})
    else:
        patch = {}
        fact_answers = (answers or {}).get("fact") or {}
        update_existing = _s(fact_answers.get("update")).strip().lower() in (
            "1", "true", "yes", "on")
        if update_existing:
            for key in ("name", "description", "grain"):
                value = _s(fact_answers.get(key))
                if value and value != _s(target.get(key)):
                    patch[key] = value
        if patch:
            plan_fact["fact"] = dict({"fact_id": fact_id}, **patch)
            actions.append({"kind": "fact_update", "id": fact_id, "data": patch})

    has_primary = any(_table_role(t) == "primary"
                      for t in (target or {}).get("tables") or [])
    table_roles = {tuple(t["table_key"]): _s(t.get("fact_role"))
                   for t in (analysis.get("parsed") or {}).get("tables") or []
                   if t.get("role") == "fact"}
    for key in fact_tables:
        if key in existing_keys:
            continue
        table_id = _ident(key[1], "table")
        existing_table_ids = {_s(t.get("table_id")) for t in
                              (target or {}).get("tables") or []}
        if table_id in existing_table_ids:
            table_id = "%s_%s" % (table_id, len(existing_table_ids) + 1)
        grain = (_analysis_table_grain(analysis, key)
                 or ([] if not target else _table_grain(catalog, key))
                 or [_s(x) for x in re.split(r"[+,]", identity["grain"])
                     if _s(x).strip()])
        role = table_roles.get(key) or ""
        if role not in FACT_TABLE_ROLES:
            role = ""
        if not role or (role != "primary" and not has_primary
                        and primary_key and tuple(primary_key) == key):
            role = ("primary" if not has_primary and primary_key
                    and tuple(primary_key) == key else "secondary")
        has_primary = has_primary or role == "primary"
        item = {
            "fact_id": fact_id, "table_id": table_id,
            "source_schema": key[0], "source_table": key[1],
            "role": role,
            "grain_keys": [x.strip() for x in grain if x.strip()],
            "sort_order": 10 + len(plan_fact["fact_tables"]) * 10,
        }
        plan_fact["fact_tables"].append(item)
        actions.append({"kind": "fact_table", "id": "%s::%s" % (fact_id, table_id),
                        "data": item})

    service_rows: list[dict] = []
    for item in scenario_list:
        service_id = _s(item.get("service_id"))
        if service_id and service_id not in [x["service_id"] for x in service_rows]:
            service_rows.append({"service_id": service_id,
                                 "database_type": _s(item.get("database_type"))})
    if synthetic and not service_rows and target:
        # source_sql 模式不强制 service：目标事实已绑定服务时复用其 binding；
        # 没有则明确跳过 field_mapping（不伪造 binding_id）。
        for service_id in _service_bindings(fact_id):
            if service_id and service_id not in [x["service_id"] for x in service_rows]:
                service_rows.append({"service_id": service_id, "database_type": ""})
    plan_fact["bindings"] = []
    for index, service in enumerate(service_rows):
        service_id = _s(service.get("service_id"))
        if not service_id:
            continue
        binding = _active_binding(fact_id, service_id) if target else {}
        if binding:
            plan_fact["bindings"].append({"binding_id": _s(binding.get("binding_id")),
                                          "service_id": service_id, "reuse": True})
            continue
        binding_id = "bind_%s" % fact_id
        if index > 0 or _binding_id_exists(binding_id):
            binding_id = "bind_%s_%s" % (fact_id, _ident(service_id))
        item = {"binding_id": binding_id, "object_type": "fact",
                "object_id": fact_id, "service_id": service_id,
                "binding_type": "self_service", "tool_name": "", "status": "active"}
        plan_fact["bindings"].append(item)
        actions.append({"kind": "binding", "id": binding_id, "data": item})
    reusable = [b for b in plan_fact["bindings"] if b.get("binding_id")]
    plan_fact["binding"] = ({"binding_id": reusable[0]["binding_id"],
                             "service_id": reusable[0].get("service_id"),
                             "reuse": bool(reusable[0].get("reuse"))}
                            if reusable else {})
    if not plan_fact["binding"].get("binding_id") and not synthetic:
        blocking.append({"kind": "binding_missing",
                         "service_id": _s(scenario.get("service_id")),
                         "hint": "场景未绑定 MCP 服务；先补齐 scenario.service_id"})
    return {"actions": actions, "questions": questions, "suggestions": suggestions,
            "blocking": blocking,
            "plan": dict(plan_fact, grain_ok=grain_ok), "grain": grain_payload}



def _described_table_map(value: Any) -> tuple[dict, list[str]]:
    """Normalize describe_table output into {(schema,table): entry}."""
    if not value:
        return {}, []
    items = value if isinstance(value, (list, tuple)) else [value]
    out: dict[tuple, dict] = {}
    errors: list[str] = []
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("columns"), list):
            schema = _s(item.get("schema") or item.get("schema_name")).strip()
            table = _s(item.get("table") or item.get("table_name")).strip()
            service = item.get("service")
            if isinstance(service, dict):
                service = service.get("service_name") or service.get("name")
            service = _s(service).strip() if service else ""
            columns = item.get("columns")
        elif isinstance(item, dict):
            for key, columns in item.items():
                if not isinstance(columns, list):
                    continue
                schema, _, table = _s(key).partition(".")
                if not table:
                    schema, table = "", schema
                out[(_s(schema).lower(), _s(table).lower())] = {
                    "schema": schema, "table": table, "columns": columns}
            continue
        else:
            errors.append("invalid_described_table")
            continue
        if not table or not isinstance(columns, list):
            errors.append("invalid_described_table")
            continue
        normalized = []
        for index, column in enumerate(columns):
            if not isinstance(column, dict):
                continue
            name = _s(column.get("name") or column.get("column_name")).strip()
            if not name:
                continue
            nullable = column.get("is_nullable", column.get("nullable", True))
            if isinstance(nullable, str):
                nullable = nullable.strip().lower() not in (
                    "no", "false", "0", "n")
            normalized.append({
                "name": name,
                "data_type": _s(column.get("data_type") or column.get("type")),
                "comment": _s(column.get("comment") or column.get("description")
                              or column.get("remarks")).strip(),
                "is_nullable": bool(nullable),
                "sort_order": int(column.get("ordinal_position") or index + 1),
            })
        out[(_s(schema).lower(), _s(table).lower())] = {
            "schema": schema, "table": table, "columns": normalized,
            "service_name": _s(service).strip()}
    return out, errors


def _fact_field_source_map(fact_catalog: dict) -> tuple[dict, dict, dict]:
    """Return field_by_id, field_by_code, source->field from active mappings."""
    fields = (fact_catalog or {}).get("fact_fields") or []
    field_by_id = {_s(f.get("field_id")): f for f in fields if _s(f.get("field_id"))}
    field_by_code = {_s(f.get("code")): f for f in fields if _s(f.get("code"))}
    source_fields: dict[tuple, dict] = {}
    for mapping in (fact_catalog or {}).get("mappings") or []:
        if _s(mapping.get("semantic_kind")) != "non_metric_field":
            continue
        field = field_by_id.get(_s(mapping.get("semantic_id")))
        if not field:
            continue
        source = (_s(mapping.get("source_schema")).lower(),
                  _s(mapping.get("source_table")).lower(),
                  _s(mapping.get("source_column")).lower())
        if all(source):
            source_fields[source] = field
    return field_by_id, field_by_code, source_fields


def _catalog_measure_columns(fact_catalog: dict) -> dict:
    """Infer measure sources from already persisted metrics.

    Existing base metrics carry ``measure_field_id`` directly. Existing
    derived metric expressions are scanned for field codes/names so a later
    scenario can recognize the same measure even when it only uses a formula.
    """
    field_by_id, field_by_code, source_fields = _fact_field_source_map(fact_catalog)
    by_name = {_s(f.get("name")).lower(): f
               for f in (fact_catalog or {}).get("fact_fields") or []
               if _s(f.get("name"))}
    base_by_code = {_s(m.get("code")).lower(): m
                    for m in (fact_catalog or {}).get("base_metrics") or []
                    if _s(m.get("code"))}
    source_by_field = {_s(f.get("field_id")): source
                       for source, f in source_fields.items()}
    out: dict[tuple, dict] = {}

    def add(source: tuple, formula: str = "") -> None:
        if not all(source):
            return
        key = (_s(source[0]).lower(), _s(source[1]).lower(),
               _s(source[2]).lower())
        out.setdefault(key, {
            "schema": source[0], "table": source[1], "column": source[2],
            "aggregation": "", "formula": formula,
            "source": "catalog_metric",
        })

    for metric in (fact_catalog or {}).get("base_metrics") or []:
        if _s(metric.get("aggregation")).lower() not in _MEASURE_AGGREGATIONS:
            continue
        field = field_by_id.get(_s(metric.get("measure_field_id")))
        if not field:
            field = field_by_code.get(_s(metric.get("measure_expression")))
        source = source_by_field.get(_s((field or {}).get("field_id")))
        if source:
            add(source, _s(metric.get("measure_expression")))
    for metric in (fact_catalog or {}).get("derived_metrics") or []:
        expression = _s(metric.get("expression"))
        for func, arg in _aggregate_calls(expression):
            if func not in _MEASURE_AGGREGATIONS:
                continue
            for _alias, name in _measure_refs(arg):
                field = field_by_code.get(_ident(name)) or by_name.get(name.lower())
                if field:
                    source = source_by_field.get(_s(field.get("field_id")))
                    if source:
                        add(source, expression)
                    continue
                base = base_by_code.get(name.lower())
                if base:
                    field = field_by_id.get(_s(base.get("measure_field_id")))
                    source = source_by_field.get(_s((field or {}).get("field_id")))
                    if source:
                        add(source, expression)
    return out


def _field_role_plan(measure_columns: dict, fact_catalog: dict,
                     decisions: dict, used_decisions: set[str],
                     resolved_ids: set[str], rejected_decisions: list[dict],
                     decision_errors: list[dict], answers: dict | None = None) -> dict:
    """Pick semantic_role for existing fact_field rows.

    Priority: ``supplements.fields[column|code].semantic_role`` (explicit) beats
    SQL formula inference.  An explicit role that differs from the persisted
    value becomes a direct ``fact_field`` update action (no extra question);
    SQL-only evidence for a descriptive field still asks for confirmation.
    """
    result = {"questions": [], "actions": [], "suggestions": [],
              "blocking": [], "errors": [], "explicit": []}
    _, field_by_code, source_fields = _fact_field_source_map(fact_catalog)
    field_by_code = {_s(key).lower(): value for key, value in field_by_code.items()}
    field_by_column: dict[str, dict] = {}
    for source, field in source_fields.items():
        field_by_column.setdefault(_s(source[2]).lower(), field)
    explicit_roles = _explicit_field_roles(answers or {})
    handled: set[str] = set()

    def _apply_explicit(field: dict, key: str, role: str) -> None:
        field_id = _s(field.get("field_id"))
        if not field_id or field_id in handled:
            return
        handled.add(field_id)
        current = _s(field.get("semantic_role")) or "descriptive"
        if current == role:
            return
        updated = dict(field)
        updated["semantic_role"] = role
        result["actions"].append({"kind": "fact_field", "id": field_id,
                                  "data": updated})
        result["explicit"].append({"field_id": field_id,
                                   "code": _s(field.get("code")),
                                   "target": key, "from": current,
                                   "semantic_role": role})

    for key, role in explicit_roles.items():
        field = field_by_code.get(key) or field_by_column.get(key)
        if field:
            _apply_explicit(field, key, role)

    for key, measure in (measure_columns or {}).items():
        field = source_fields.get(tuple(key))
        if not field:
            continue
        field_id = _s(field.get("field_id"))
        if field_id in handled:
            continue
        current = _s(field.get("semantic_role")) or "descriptive"
        if current == "measure":
            continue
        qid = _qid("fact_field_role", "%s.%s.%s" % tuple(key))
        option, _value = _decision_choice(decisions, qid)
        question = {
            "id": qid, "kind": "fact_field_role", "target": "fact_field:%s" % field_id,
            "blocking": True, "field_id": field_id,
            "table": "%s.%s" % (key[0], key[1]), "column": key[2],
            "current": current, "proposed": "measure",
            "formula": _s(measure.get("formula")),
            "prompt": "SELECT 聚合公式表明字段 %s.%s 是度量字段；是否更新 semantic_role？"
                      % (key[1], key[2]),
        }
        if not option:
            result["questions"].append(question)
            continue
        used_decisions.add(qid)
        if option == "keep_existing":
            resolved_ids.add(qid)
        elif option == "reject":
            rejected_decisions.append({"question_id": qid, "option": option,
                                       "kind": "fact_field_role"})
        elif option == "apply_role":
            updated = dict(field)
            updated["semantic_role"] = "measure"
            result["actions"].append({
                "kind": "fact_field", "id": field_id, "data": updated})
            resolved_ids.add(qid)
        else:
            decision_errors.append({"question_id": qid, "option": option,
                                    "error": "invalid_option"})
    return result


def _fact_table_field_plan(fact_tables: list, described: Any, fact_catalog: dict,
                           answers: dict, ids: list[str], decisions: dict,
                           used_decisions: set[str], resolved_ids: set[str],
                           rejected_decisions: list[dict],
                           decision_errors: list[dict],
                           matched: dict, service_name: str = "",
                           measure_columns: dict | None = None,
                           label_usage: set | None = None) -> dict:
    """Enrich fact_field from describe_table + user field_comments.

    New fields are created only when a user/describe comment exists. Missing
    comments are non-blocking ``field_comment`` questions. Existing fields are
    never changed without a blocking decision; described columns absent from
    fact_field get a ``fact_field_remove`` question. Callers cannot inject actions.
    """
    result = {"new_candidates": [], "questions": [], "suggestions": [],
              "actions": [], "blocking": [], "errors": [],
              "drop_sql_candidates": []}
    table_map, parse_errors = _described_table_map(described)
    if parse_errors:
        result["blocking"].append({"kind": "described_tables_invalid",
                                   "errors": parse_errors})
    if not fact_tables:
        result["blocking"].append({"kind": "fact_table_missing",
                                   "hint": "field_scope=fact_table 需要先识别事实表"})
        return result
    _, _, source_fields = _fact_field_source_map(fact_catalog)
    sql_candidates = (matched.get("missing", {}) or {}).get("fact_fields") or []
    sql_by_source = {}
    for cand in sql_candidates:
        source = (_s((cand.get("source") or {}).get("schema")).lower(),
                  _s((cand.get("source") or {}).get("table")).lower(),
                  _s((cand.get("source") or {}).get("column")).lower())
        if all(source):
            sql_by_source[source] = cand
    comments = (answers.get("field_comments") or {})
    explicit_roles = _explicit_field_roles(answers)
    described_columns_all: set[str] = set()
    for schema, table in fact_tables:
        key = (_s(schema).lower(), _s(table).lower())
        entry = table_map.get(key)
        if not entry:
            result["blocking"].append({
                "kind": "described_table_required", "schema": schema,
                "table": table,
                "hint": "field_scope=fact_table 必须用场景绑定 MCP 的 describe_table 获取该事实表列后传入 described_tables",
            })
            continue
        described_service = _s(entry.get("service_name")).strip()
        if (service_name and described_service
                and described_service != _s(service_name).strip()):
            result["blocking"].append({
                "kind": "described_service_mismatch", "schema": schema,
                "table": table, "expected_service": _s(service_name),
                "described_service": described_service,
                "hint": "describe_table 不是场景绑定服务的结果；禁止跨服务补字段"})
            continue
        columns = entry.get("columns") or []
        if not columns:
            result["blocking"].append({
                "kind": "described_table_empty", "schema": schema, "table": table,
                "hint": "describe_table 返回 0 列；先确认表和服务"})
            continue
        described_columns = {_s(c.get("name")).lower(): c for c in columns}
        described_columns_all.update(described_columns)
        table_source_fields = {
            source: field for source, field in source_fields.items()
            if source[0] == key[0] and source[1] == key[1]}
        # A SQL column absent from describe_table is a schema mismatch: never
        # create a fact_field silently; ask for a corrected describe result.
        for sql_source, sql_cand in list(sql_by_source.items()):
            if (sql_source[0] == key[0] and sql_source[1] == key[1]
                    and sql_source[2] not in described_columns):
                result["drop_sql_candidates"].append(sql_cand)
                result["suggestions"].append({
                    "kind": "field_not_in_describe", "blocking": False,
                    "target": "fact_field:%s.%s.%s" % (
                        schema, table, sql_source[2]),
                    "table": "%s.%s" % (schema, table),
                    "column": sql_source[2],
                    "prompt": "SQL 字段 %s.%s 不在 describe_table 结果中；请确认事实表/服务，未新增 fact_field"
                              % (table, sql_source[2]),
                })
        # Existing mapped fields absent from describe_table -> ask to deactivate.
        for source, field in sorted(table_source_fields.items()):
            if source[2] in described_columns:
                continue
            field_id = _s(field.get("field_id"))
            qid = _qid("fact_field_remove",
                       "%s.%s.%s" % (key[0], key[1], source[2]))
            option, _value = _decision_choice(decisions, qid)
            question = {
                "id": qid, "kind": "fact_field_remove",
                "target": "fact_field:%s" % field_id,
                "blocking": True, "field_id": field_id, "column": source[2],
                "table": "%s.%s" % (schema, table),
                "prompt": "describe_table 不再包含字段 %s.%s；是否停用 fact_field？"
                          % (table, source[2]),
            }
            if not option:
                result["questions"].append(question)
                continue
            used_decisions.add(qid)
            if option == "keep":
                resolved_ids.add(qid)
            elif option == "reject":
                rejected_decisions.append({"question_id": qid, "option": option,
                                           "kind": "fact_field_remove"})
            elif option == "deactivate":
                result["actions"] += [
                    {"kind": "fact_field_disable", "id": field_id,
                     "data": {"field_id": field_id}},
                    {"kind": "field_mapping_disable", "id": field_id,
                     "data": {"field_id": field_id}},
                    {"kind": "enum_mapping_disable", "id": field_id,
                     "data": {"field_id": field_id}},
                ]
                resolved_ids.add(qid)
            else:
                decision_errors.append({"question_id": qid, "option": option,
                                        "error": "invalid_option"})
        # Described columns: update existing, create only when comment exists.
        for index, column in enumerate(described_columns.values()):
            column_name = _s(column.get("name"))
            label_name, label_key = _label_match(answers, column_name)
            user_comment = (_s(comments.get(column_name)).strip()
                            or label_name
                            or _s((answers.get("fields") or {}).get(
                                column_name, {}).get("description")).strip())
            if label_key and label_name and user_comment == label_name \
                    and label_usage is not None:
                label_usage.add(label_key)
            described_comment = _s(column.get("comment")).strip()
            comment = user_comment or described_comment
            source = (key[0], key[1], column_name.lower())
            existing = table_source_fields.get(source)
            if existing:
                current = _s(existing.get("description")) or _s(existing.get("name"))
                if comment and comment != current:
                    qid = _qid("fact_field_update",
                               "%s.%s.%s" % (key[0], key[1], column_name.lower()))
                    option, _value = _decision_choice(decisions, qid)
                    question = {
                        "id": qid, "kind": "fact_field_update",
                        "target": "fact_field:%s" % _s(existing.get("field_id")),
                        "blocking": True, "field_id": _s(existing.get("field_id")),
                        "column": column_name, "table": "%s.%s" % (schema, table),
                        "current": current, "proposed": comment,
                        "prompt": "字段 %s.%s 的说明发生变化；是否更新 fact_field？"
                                  % (table, column_name),
                    }
                    if not option:
                        result["questions"].append(question)
                    else:
                        used_decisions.add(qid)
                        if option == "keep_existing":
                            resolved_ids.add(qid)
                        elif option == "reject":
                            rejected_decisions.append({"question_id": qid,
                                                       "option": option,
                                                       "kind": "fact_field_update"})
                        elif option == "apply_description":
                            updated = dict(existing)
                            # field_comments is the explicit comment source; keep
                            # name/description consistent with the confirmed value.
                            updated["name"] = comment
                            updated["description"] = comment
                            result["actions"].append({
                                "kind": "fact_field",
                                "id": _s(existing.get("field_id")),
                                "data": updated})
                            resolved_ids.add(qid)
                        else:
                            decision_errors.append({"question_id": qid,
                                                    "option": option,
                                                    "error": "invalid_option"})
                continue
            sql_cand = sql_by_source.get(source)
            if sql_cand is not None:
                if comment:
                    if not _s(sql_cand.get("description")):
                        sql_cand["description"] = comment
                else:
                    # Explicit fact_table scope is comment-gated even for SQL
                    # columns: no user/describe comment -> do not create fact_field.
                    result["drop_sql_candidates"].append(sql_cand)
                    result["questions"].append({
                        "kind": "field_comment", "blocking": False,
                        "target": "fact_field:%s.%s.%s" % (
                            schema, table, column_name),
                        "table": "%s.%s" % (schema, table),
                        "column": column_name,
                        "prompt": "字段 %s.%s 没有 comment；提供 field_comment 后才会新增 fact_field"
                                  % (table, column_name),
                    })
                continue
            if not comment:
                result["questions"].append({
                    "kind": "field_comment", "blocking": False,
                    "target": "fact_field:%s.%s.%s" % (schema, table, column_name),
                    "table": "%s.%s" % (schema, table), "column": column_name,
                    "prompt": "字段 %s.%s 没有 comment；提供 field_comment 后才会新增 fact_field"
                              % (table, column_name),
                })
                continue
            measure = (measure_columns or {}).get(
                (key[0], key[1], column_name.lower()))
            code = _ident(column_name, column_name)
            # 显式 semantic_role 高于 SQL 公式推断；没有显式值才看公式。
            explicit_role = (explicit_roles.get(column_name.lower())
                             or explicit_roles.get(code.lower()))
            result["new_candidates"].append({
                "kind": "fact_field", "table": [schema, table], "column": column_name,
                "alias": "", "label": "", "code": code,
                "source": {"schema": schema, "table": table, "column": column_name},
                "role": "display",
                "semantic_role": explicit_role or ("measure" if measure else "descriptive"),
                "data_type": _s(column.get("data_type")) or "text",
                "is_nullable": bool(column.get("is_nullable", True)),
                "boolean": _s(column.get("data_type")).lower() == "boolean",
                "description": comment, "scenario_ids": list(ids),
                "sort_order": 1000 + index * 10,
            })
    # User comments outside described fact-table columns must not be silently dropped.
    for field, comment in comments.items():
        fname = _s(field).strip()
        if not fname or not _s(comment).strip():
            continue
        if not any(fname.lower() == col for col in described_columns_all):
            result["suggestions"].append({
                "kind": "field_comment_not_in_describe", "blocking": False,
                "field": fname,
                "prompt": "字段 comment %s 不在 describe_table 的事实表列中，未新增 fact_field"
                          % fname,
            })
    return result


def _synonym_plan(fact_catalog: dict, answers: dict, plan_fact: dict,
                  matched: dict | None = None) -> dict:
    """`aliases`/`synonyms` supplement → 已有对象的 synonyms 更新动作。

    SQL 别名仍是主名称来源；这里只补同义词。新对象在创建时已把 aliases 合并进
    synonyms，因此不会再额外生成更新动作。
    """
    result = {"actions": [], "suggestions": [], "applied": [],
              "unresolved": []}
    alias_map = _alias_map(answers)
    if not alias_map:
        return result
    _, field_by_code, source_fields = _fact_field_source_map(fact_catalog)
    field_by_code = {_s(key).lower(): value for key, value in field_by_code.items()}
    field_by_column: dict[str, dict] = {}
    for source, field in source_fields.items():
        field_by_column.setdefault(_s(source[2]).lower(), field)
    base_by_code = {_s(m.get("code")).lower(): m
                    for m in fact_catalog.get("base_metrics") or []
                    if _s(m.get("code"))}
    derived_by_code = {_s(m.get("code")).lower(): m
                       for m in fact_catalog.get("derived_metrics") or []
                       if _s(m.get("code"))}
    base_by_name = {_s(m.get("name")).lower(): m
                    for m in fact_catalog.get("base_metrics") or []
                    if _s(m.get("name"))}
    derived_by_name = {_s(m.get("name")).lower(): m
                       for m in fact_catalog.get("derived_metrics") or []
                       if _s(m.get("name"))}
    field_by_name = {_s(f.get("name")).lower(): f
                     for f in fact_catalog.get("fact_fields") or []
                     if _s(f.get("name"))}
    synonym_matches: dict[str, tuple] = {}
    for kind, items in (("base_metric", fact_catalog.get("base_metrics") or []),
                        ("derived_metric", fact_catalog.get("derived_metrics") or []),
                        ("fact_field", fact_catalog.get("fact_fields") or [])):
        for item in items:
            for text in _synonym_list(item.get("synonyms")):
                synonym_matches.setdefault(text.lower(), (kind, item))

    created: dict[str, set[str]] = {
        "base_metric": {_s(m.get("metric_id"))
                        for m in plan_fact.get("base_metrics") or []},
        "derived_metric": {_s(m.get("metric_id"))
                           for m in plan_fact.get("derived_metrics") or []},
        "fact_field": {_s(f.get("field_id"))
                       for f in plan_fact.get("fact_fields") or []},
    }
    created_keys: dict[str, set[str]] = {}
    # SQL 候选的 alias/label/column 也可能被用户用来指代新对象；只对**真正进了
    # plan_fact** 的候选做映射，避免冲突被跳过时错误声称 aliases 已应用。
    missing = (matched or {}).get("missing") or {}
    cand_index: dict[str, dict] = {}
    for kind, cands in (("base_metric", missing.get("base_metrics") or []),
                        ("derived_metric", missing.get("derived_metrics") or []),
                        ("fact_field", missing.get("fact_fields") or [])):
        index: dict[str, dict] = {}
        for cand in cands:
            for value in (cand.get("code"), cand.get("alias"), cand.get("label"),
                          cand.get("column")):
                text = _s(value).strip().lower()
                if text:
                    index.setdefault(text, cand)
        cand_index[kind] = index
    for kind, items in (("base_metric", plan_fact.get("base_metrics") or []),
                        ("derived_metric", plan_fact.get("derived_metrics") or []),
                        ("fact_field", plan_fact.get("fact_fields") or [])):
        keys: set[str] = set()
        index = cand_index.get(kind) or {}
        for item in items:
            item_keys = [_s(item.get(k)).strip().lower()
                         for k in ("code", "name", "column")]
            keys.update(text for text in item_keys if text)
            for text in item_keys:
                cand = index.get(text)
                if not cand:
                    continue
                for value in (cand.get("code"), cand.get("alias"),
                              cand.get("label"), cand.get("column")):
                    text = _s(value).strip().lower()
                    if text:
                        keys.add(text)
        created_keys[kind] = keys

    def _match(target: str):
        key = _s(target).strip().lower()
        for kind, by_code in (("base_metric", base_by_code),
                              ("derived_metric", derived_by_code),
                              ("fact_field", field_by_code)):
            if key in by_code:
                return kind, by_code[key]
        for kind, by_name in (("base_metric", base_by_name),
                              ("derived_metric", derived_by_name),
                              ("fact_field", field_by_name)):
            if key in by_name:
                return kind, by_name[key]
        if key in synonym_matches:
            return synonym_matches[key]
        if key in field_by_column:
            return "fact_field", field_by_column[key]
        return "", {}

    action_kinds = {"base_metric": "base_metric_synonyms",
                    "derived_metric": "derived_metric_synonyms",
                    "fact_field": "fact_field_synonyms"}
    id_fields = {"base_metric": "metric_id", "derived_metric": "metric_id",
                 "fact_field": "field_id"}
    # 同一个对象可能被多个 alias key（code/name/既有 synonym）命中：先按对象
    # 累积合并，最后每个对象只生成一条 UPDATE，避免后一条覆盖前一条。
    planned: dict[tuple, dict] = {}
    for target in sorted(alias_map):
        values = alias_map[target]
        key = _s(target).strip().lower()
        new_kind = next((kind for kind in created_keys
                         if key in created_keys[kind]), "")
        if new_kind:
            # 新对象创建动作已带 aliases；记录为已应用，不再生成重复更新。
            result["applied"].append({"target": target, "kind": new_kind,
                                      "created": True, "synonyms": values})
            continue
        kind, entity = _match(target)
        if not entity:
            result["unresolved"].append({"target": target, "synonyms": values})
            result["suggestions"].append({
                "kind": "alias_unresolved", "blocking": False,
                "target": "alias:%s" % target,
                "prompt": "aliases 目标「%s」不是当前事实的 base_metric/"
                          "derived_metric/fact_field；未写入 synonyms" % target,
            })
            continue
        entity_id = _s(entity.get(id_fields[kind]))
        if not entity_id or entity_id in created[kind]:
            result["applied"].append({"target": target, "kind": kind,
                                      "id": entity_id, "created": True,
                                      "synonyms": values})
            continue
        planned_key = (kind, entity_id)
        entry = planned.get(planned_key)
        if entry is None:
            existing = _synonym_list(entity.get("synonyms"))
            entry = {"id": entity_id, "code": _s(entity.get("code")),
                     "name": _s(entity.get("name")), "semantic_kind": kind,
                     "synonyms": existing, "previous": existing, "added": []}
            planned[planned_key] = entry
        added = [text for text in values if text not in entry["synonyms"]]
        entry["synonyms"] = entry["synonyms"] + added
        entry["added"] = entry["added"] + added
        result["applied"].append({"target": target, "kind": kind,
                                  "id": entity_id, "added": added,
                                  "synonyms": list(entry["synonyms"])})
    for entry in planned.values():
        if not entry["added"]:
            continue
        result["actions"].append({
            "kind": action_kinds[entry["semantic_kind"]], "id": entry["id"],
            "data": {"id": entry["id"], "code": entry["code"],
                     "name": entry["name"],
                     "semantic_kind": entry["semantic_kind"],
                     "synonyms": entry["synonyms"],
                     "previous": entry["previous"]},
        })
    return result


def _code_id_map(table, fact_id, id_col):
    rows = _rows("SELECT code, %s AS id FROM %s WHERE fact_id=%s"
                 % (id_col, table, _q(fact_id)))
    return {_s(r.get("code")): _s(r.get("id")) for r in rows}


def _mapping_id_map(binding_id):
    if not binding_id:
        return {}
    rows = _rows("SELECT mapping_id, semantic_kind, semantic_id "
                 "FROM analytics.field_mapping WHERE binding_id=%s" % _q(binding_id))
    return {(_s(r.get("semantic_kind")), _s(r.get("semantic_id"))): _s(r.get("mapping_id"))
            for r in rows}


def _metric_actions(scenario: dict, catalog: dict, analysis: dict, target: dict,
                    plan_fact: dict, fact_catalog: dict, answers: dict,
                    matched: dict, scenarios: list | None = None,
                    label_usage: set | None = None) -> dict:
    """缺失指标 / 字段 / 映射 / 枚举 / 维度 / 场景关联 的动作与问题。"""
    actions: list[dict] = []
    questions: list[dict] = []
    suggestions: list[dict] = []
    blocking: list[dict] = []
    fact_id, fact_code = plan_fact["fact_id"], plan_fact["code"]
    fact_tables = [tuple(k) for k in analysis.get("fact_tables") or []]
    all_tables = list(dict.fromkeys(fact_tables + [
        (_s(t.get("source_schema")), _s(t.get("source_table")))
        for t in (target or {}).get("tables") or []]))
    primary_key = list(analysis.get("primary_fact_table") or [])
    if tuple(primary_key) not in all_tables:
        primary_key = list(fact_tables[0]) if fact_tables else []
    for table in (target or {}).get("tables") or []:
        if _table_role(table) == "primary":
            primary_key = [_s(table.get("source_schema")),
                           _s(table.get("source_table"))]
            break
    bindings = [b for b in plan_fact.get("bindings") or [] if b.get("binding_id")]
    if not bindings:
        binding = plan_fact.get("binding") or {}
        bindings = [binding] if binding.get("binding_id") else [{}]
    base_ids = _code_id_map("analytics.base_metric", fact_id, "metric_id") if target else {}
    derived_ids = _code_id_map("analytics.derived_metric", fact_id, "metric_id") if target else {}
    field_ids = _code_id_map("analytics.fact_field", fact_id, "field_id") if target else {}
    mapping_ids: dict[str, dict] = {}
    for binding in bindings:
        binding_id = _s(binding.get("binding_id"))
        mapping_ids[binding_id] = _mapping_id_map(binding_id) if binding_id else {}

    def scoped_answers(cand: dict) -> dict:
        scenario_ids = [sid for sid in cand.get("scenario_ids") or [] if sid]
        if not scenario_ids:
            return answers
        context = analysis.get("answers_context") or {}
        if not context:
            merged = answers
            for sid in scenario_ids:
                merged = _scoped_answers(merged, sid)
            return merged
        base_by_sid = context.get("base_by_sid") or {}
        merged: dict = {}
        for sid in scenario_ids:
            merged = _merge_answers(merged, base_by_sid.get(sid) or {})
        merged = _merge_answers(merged, context.get("user") or {})
        for sid in scenario_ids:
            merged = _scoped_answers(merged, sid)
        return merged

    def _binding_suffix(index: int, binding: dict) -> str:
        if index == 0:
            return ""
        return "_" + _ident(binding.get("service_id") or binding.get("binding_id"))

    def _mapping_skipped() -> None:
        if any(_s(s.get("kind")) == "mapping_skipped_no_binding" for s in suggestions):
            return
        suggestions.append({
            "kind": "mapping_skipped_no_binding", "blocking": False,
            "target": "fact:%s" % fact_id,
            "prompt": "事实没有 active binding（未给可用 service_name）；本次只写事实/字段/指标，"
                      "不写 field_mapping/enum_mapping；登记服务或绑定后重跑 plan 补映射",
        })

    def add_mappings(kind: str, semantic_id: str, code: str, source: dict,
                     data_type: str, aggregation: str = "", expression: str = "",
                     sort_order: int = 0) -> None:
        for index, binding in enumerate(bindings):
            binding_id = _s(binding.get("binding_id"))
            if not binding_id:
                # 没有 binding 不能伪造 field_mapping.binding_id；明确跳过，不静默。
                _mapping_skipped()
                continue
            existing = (mapping_ids.get(binding_id) or {}).get((kind, semantic_id), "")
            prefix = "metric" if kind == "base_metric" else "field"
            mapping_id = existing or ("map_%s_%s_%s%s" % (
                fact_code, prefix, code, _binding_suffix(index, binding)))
            mapping = {
                "mapping_id": mapping_id, "binding_id": binding_id,
                "semantic_kind": kind, "semantic_id": semantic_id,
                "source_type": "mcp_table",
                "source_schema": _s(source.get("schema")),
                "source_table": _s(source.get("table")),
                "source_column": _s(source.get("column")),
                "data_type": data_type, "aggregation": aggregation,
                "expression": expression, "sort_order": sort_order,
                "status": "active",
            }
            plan_fact["field_mappings"].append(mapping)
            actions.append({"kind": "field_mapping", "id": mapping_id,
                            "data": mapping})

    def add_enums(semantic_id: str, code: str, source: dict, labels: dict,
                  sort_order: int = 0) -> None:
        database_type = _s(scenario.get("database_type")).lower()
        for index, binding in enumerate(bindings):
            binding_id = _s(binding.get("binding_id"))
            if not binding_id:
                _mapping_skipped()
                continue
            suffix = _binding_suffix(index, binding)
            for physical, label in labels.items():
                if not label:
                    continue
                physical_value = physical
                if database_type == "postgresql":
                    physical_value = "t" if physical == "true" else "f"
                enum = {
                    "enum_id": "enum_%s_%s_%s%s" % (fact_code, code, physical, suffix),
                    "binding_id": binding_id, "semantic_kind": "non_metric_field",
                    "semantic_id": semantic_id, "semantic_value": physical,
                    "semantic_label": label, "source_schema": source["schema"],
                    "source_table": source["table"], "source_column": source["column"],
                    "physical_value": physical_value, "status": "active",
                }
                plan_fact["enum_mappings"].append(enum)
                actions.append({"kind": "enum_mapping", "id": enum["enum_id"],
                                "data": enum})


    seen_metric_ids: set[str] = set()
    for index, cand in enumerate(matched["missing"]["base_metrics"]):
        sql_code = _s(cand.get("code"))
        alias = _s(cand.get("alias"))
        label = _s(cand.get("label"))
        lookup = _ident(sql_code or alias or label)
        scoped = scoped_answers(cand)
        answer = (_metric_answer(scoped, lookup) or _metric_answer(scoped, label)
                  or _metric_answer(scoped, alias))
        # code 保持既有契约：SQL alias/稳定 hash 为默认，answers.metrics.code 可显式覆盖
        # （golden 015 用 answers.code 归一 SQL alias，例如 total_tokens_sum → total_tokens）。
        code = _ident(_s(answer.get("code")) or lookup)
        # 名称 SQL 中文别名优先；SQL 为空/非中文才用 answers.labels/alias/列名兜底。
        answer_label, label_key = _label_match(scoped, code, sql_code, alias, label)
        name = _first_label(label, answer_label, alias, code)
        if label_key and answer_label and name == answer_label \
                and label_usage is not None:
            label_usage.add(label_key)
        if not _has_cjk(name) and not cand.get("auto_count"):
            suggestions.append(_label_question("base_metric", code,
                                               label or alias or code))
        # 聚合与 FILTER 以 SQL 解析值为先；answers 只补 SQL 提不出的部分。
        aggregation = (_s(cand.get("aggregation"))
                       or _s(answer.get("aggregation")) or "count")
        source = _fixed_source(cand, all_tables, primary_key, catalog, analysis)
        measure = _measure_expression(dict(cand, aggregation=aggregation), source)
        if not _s(cand.get("arg")).strip():
            # 没有聚合参数（极少数 SQL 形态）时才用 answers 的度量表达式兜底。
            measure = _s(answer.get("measure_expression")) or measure
        metric_grain = _s(answer.get("metric_grain")) or _metric_grain(analysis)
        filter_expr = _s(cand.get("filter")) or _s(answer.get("filter_expression"))
        conflict = _existing_code_conflict(
            "base_metric", code, dict(cand, aggregation=aggregation),
            fact_catalog, source)
        if conflict:
            questions.append(conflict)
            continue
        metric_id = base_ids.get(code, "") or "bm_%s_%s" % (fact_code, code)
        if metric_id in seen_metric_ids:
            continue
        seen_metric_ids.add(metric_id)
        description = _s(answer.get("description")) or _default_metric_description(
            cand, name, aggregation, measure, filter_expr, metric_grain)
        unit = _s(answer.get("unit")) or _infer_unit(
            source.get("column"), name, aggregation)
        additivity = _s(answer.get("additivity")) or _default_additivity(
            dict(cand, aggregation=aggregation))
        synonyms = (_synonym_list(answer.get("synonyms"))
                    or [name, label, alias, code])
        synonyms = _with_aliases(scoped, synonyms, code, sql_code, alias, label, name)
        additivity_scope = answer.get("additivity_scope")
        if not isinstance(additivity_scope, dict):
            additivity_scope = {}
        item = {
            "metric_id": metric_id, "fact_id": fact_id, "code": code,
            "name": name,
            "description": description,
            "data_type": _s(answer.get("data_type"))
            or ("integer" if aggregation in ("count", "count_distinct")
                else "numeric"),
            "unit": unit,
            "aggregation": aggregation,
            "additivity": additivity,
            "additivity_scope": additivity_scope,
            "measure_field_id": _s(answer.get("measure_field_id")),
            "measure_expression": measure,
            "filter_expression": filter_expr,
            "filter_description": (_s(answer.get("filter_description"))
                                   or _default_filter_description(filter_expr)),
            "metric_grain": metric_grain,
            "synonyms": synonyms,
            "sort_order": int(answer.get("sort_order") or 100 + index * 10),
            "status": "active",
        }
        plan_fact["base_metrics"].append(item)
        actions.append({"kind": "base_metric", "id": metric_id, "data": item})
        add_mappings("base_metric", metric_id, code, source, item["data_type"],
                     aggregation, item["filter_expression"], item["sort_order"])

    for index, cand in enumerate(matched["missing"]["derived_metrics"]):
        sql_code = _ident(_s(cand.get("code")) or _s(cand.get("alias")))
        alias = _s(cand.get("alias"))
        label = _s(cand.get("label"))
        scoped = scoped_answers(cand)
        answer = (_metric_answer(scoped, sql_code)
                  or _metric_answer(scoped, label)
                  or _metric_answer(scoped, alias))
        code = _ident(_s(answer.get("code")) or sql_code)
        # 名称 SQL 中文别名优先；SQL 为空/非中文才用 answers/alias 兜底。
        answer_label, label_key = _label_match(scoped, code, sql_code, alias, label)
        name = _first_label(label, answer_label, alias, code)
        if label_key and answer_label and name == answer_label \
                and label_usage is not None:
            label_usage.add(label_key)
        if not _has_cjk(name):
            suggestions.append(_label_question("derived_metric", code,
                                               label or alias or code))
        # 表达式是 SQL 口径的第一来源；answers 仅在 SQL 没给出表达式时兜底。
        expression = _s(cand.get("expression")) or _s(answer.get("expression"))
        conflict = _existing_code_conflict(
            "derived_metric", code, cand, fact_catalog, {}, expression)
        if conflict:
            questions.append(conflict)
            continue
        metric_id = derived_ids.get(code, "") or "dm_%s_%s" % (fact_code, code)
        if metric_id in seen_metric_ids:
            continue
        seen_metric_ids.add(metric_id)
        metric_grain = _s(answer.get("metric_grain")) or _metric_grain(analysis)
        description = (_s(answer.get("description"))
                       or "按表达式 `%s` 计算；事实粒度：%s。"
                          % (expression or "—", metric_grain or "—"))
        unit = (_s(answer.get("unit"))
                or _infer_unit("", name, "avg"))
        synonyms = (_synonym_list(answer.get("synonyms"))
                    or [name, label, alias, code])
        synonyms = _with_aliases(scoped, synonyms, code, sql_code, alias, label, name)
        item = {
            "metric_id": metric_id, "fact_id": fact_id, "code": code,
            "name": name,
            "description": description,
            "expression_language": _s(answer.get("expression_language")) or "pseudo",
            "expression": expression,
            "unit": unit,
            "metric_grain": metric_grain,
            "synonyms": synonyms,
            "sort_order": int(answer.get("sort_order") or 100 + index * 10),
            "status": "active",
        }
        plan_fact["derived_metrics"].append(item)
        actions.append({"kind": "derived_metric", "id": metric_id, "data": item})
    seen_field_ids: set[str] = set()
    for index, cand in enumerate(matched["missing"]["fact_fields"]):
        column = _s(cand.get("column"))
        code = _ident(_s(cand.get("code")) or column, column)
        alias = _s(cand.get("alias")) or column
        label = _s(cand.get("label"))
        scoped = scoped_answers(cand)
        answer = _field_answer(scoped, column) or _field_answer(scoped, code)
        sql_name = _strip_enum_hint(label)
        # 字段名同样 SQL 中文别名优先；answers.labels 只在 SQL 名称缺失/非中文时兜底。
        # described-table comment 作为最后名称兜底；用户 field_comment 仍优先。
        answer_label, label_key = _label_match(scoped, code, column)
        name = _first_label(sql_name, answer_label,
                            _s(cand.get("description")), alias, code)
        if label_key and answer_label and name == answer_label \
                and label_usage is not None:
            label_usage.add(label_key)
        if not _has_cjk(name):
            suggestions.append(_label_question("fact_field", code,
                                               sql_name or alias))
        is_bool = bool(cand.get("boolean"))
        # 枚举提示也是 SQL 别名优先；answers.enums 只在别名没有 true=/false= 时兜底。
        enums = (_enum_hint(label) or _enum_hint(alias)
                 or _enum_answer(scoped, code, column))
        is_enum = bool(answer.get("is_enum", is_bool or bool(enums)))
        field_type = (_s(answer.get("data_type"))
                      or _s(cand.get("data_type"))
                      or ("boolean" if is_bool else "text"))
        role = _s(answer.get("role")) or _s(cand.get("role")) or "display"
        semantic_role = (_s(answer.get("semantic_role"))
                        or _semantic_role(role, dict(cand, boolean=is_bool)))
        field_id = field_ids.get(code, "") or "ff_%s_%s" % (fact_code, code)
        if field_id in seen_field_ids:
            continue
        seen_field_ids.add(field_id)
        source = _fixed_source(cand, all_tables, primary_key, catalog, analysis)
        synonyms = _synonym_list(answer.get("synonyms")) or [name, alias, code]
        synonyms = _with_aliases(scoped, synonyms, code, column, alias, label,
                                 sql_name, name)
        description = (_s(answer.get("description"))
                       or _s(cand.get("description")))
        if not description and semantic_role == "measure":
            description = next(
                (_s(m.get("description")) for m in plan_fact["base_metrics"]
                 if _s(m.get("measure_expression")) == code
                 and _s(m.get("description"))),
                "度量字段：%s。" % name)
        item = {
            "field_id": field_id, "fact_id": fact_id, "code": code, "name": name,
            "description": description,
            "data_type": field_type, "role": role,
            "semantic_role": semantic_role,
            "unit": _s(answer.get("unit")) or _infer_unit(
                source.get("column"), name, ""),
            "synonyms": synonyms,
            "is_nullable": bool(answer.get(
                "is_nullable", cand.get("is_nullable", True))),
            "value_domain": _s(answer.get("value_domain")),
            "is_enum": is_enum,
            "sort_order": int(answer.get("sort_order")
                              or cand.get("sort_order")
                              or 100 + index * 10),
            "status": "active",
        }
        plan_fact["fact_fields"].append(item)
        actions.append({"kind": "fact_field", "id": field_id, "data": item})
        add_mappings("non_metric_field", field_id, code, source, field_type,
                     "", "", item["sort_order"])
        labels = {"true": _s(enums.get("true")),
                  "false": _s(enums.get("false"))}
        if is_bool and not all(labels.values()):
            # 布尔枚举没有中文时保留物理值 true/false，只做非阻断补充；不伪造业务值域。
            suggestions.append({
                "kind": "enum", "semantic_kind": "fact_field", "code": code,
                "target": "fact_field:%s" % code, "values": ["true", "false"],
                "prompt": "可选补充：「%s」枚举值 true/false 的中文含义；"
                          "缺省保留物理值，不阻断" % (sql_name or alias or code),
                "blocking": False})
        add_enums(field_id, code, source, labels, item["sort_order"])

    # 度量字段先登记后，回填 base_metric.measure_field_id；只链接 measure 角色，
    # 不把 count 的计数键误当成数值度量。
    measure_field_ids = {
        _s(f.get("code")): _s(f.get("field_id"))
        for f in plan_fact.get("fact_fields") or []
        if _s(f.get("semantic_role")) == "measure"
    }
    for metric in plan_fact.get("base_metrics") or []:
        if _s(metric.get("measure_field_id")):
            continue
        measure_code = _s(metric.get("measure_expression"))
        metric["measure_field_id"] = measure_field_ids.get(measure_code, "")

    for index, link in enumerate(matched["missing"]["dimensions"]):
        dim = catalog["dimensions_by_id"].get(_s(link.get("dimension_id"))) or {}
        item = {
            "fact_id": fact_id, "dimension_id": _s(link.get("dimension_id")),
            "key_code": _s(link.get("key_code") or dim.get("member_key")
                           or link.get("fact_key")),
            "role": "group_by", "fact_key": _s(link.get("fact_key")),
            "dimension_key": _s(link.get("dimension_key")),
            "join_type": _s(link.get("join_type")) or "none", "status": "active",
            "sort_order": 100 + index * 10,
        }
        plan_fact["fact_dimensions"].append(item)
        actions.append({"kind": "fact_dimension",
                        "id": "%s::%s" % (fact_id, item["dimension_id"]),
                        "data": item})

    scenario_id = _s(scenario.get("scenario_id"))
    grain_ok = bool(plan_fact.get("grain_ok", True))
    grain_by_sid = {_s(x.get("scenario_id")): bool(x.get("compatible"))
                    for x in (plan_fact.get("grain_payload") or {}).get("per_scenario") or []}
    plan_fact["scenario_facts"] = []
    for item_scenario in [s for s in (scenarios or [scenario]) if s]:
        sid = _s(item_scenario.get("scenario_id"))
        if not sid or not grain_by_sid.get(sid, grain_ok):
            continue
        linked = _one(
            "SELECT scenario_id FROM analytics.scenario_fact "
            " WHERE scenario_id=%s AND fact_id=%s" % (_q(sid), _q(fact_id)))
        if linked:
            continue
        item = {"scenario_id": sid, "fact_id": fact_id,
                "sort_order": 10, "note": "从场景 SQL 提取语义层",
                "status": "active"}
        plan_fact["scenario_facts"].append(item)
        if sid == scenario_id or not plan_fact.get("scenario_fact"):
            plan_fact["scenario_fact"] = item
        actions.append({"kind": "scenario_fact",
                        "id": "%s::%s" % (sid, fact_id), "data": item})

    return {"actions": actions, "questions": questions,
            "suggestions": suggestions, "blocking": blocking}


# ---------------------------------------------------------------------------
# 计划入口
# ---------------------------------------------------------------------------
def _source_service(service_name: str = "") -> tuple[dict, list[str]]:
    """source_sql 模式解析 analytics 本地服务（按 service_name 精确匹配）。

    只读 `analytics.mcp_service`，不读平台 `mcp_services`，也不要求外部 service_id。
    未提供/查不到时返回空服务，由调用方降级为“只写事实/字段/指标，跳过 mapping”。
    """
    name = _s(service_name).strip()
    if not name:
        return {}, ["service_name_not_provided: 未提供 service_name；本次不写 "
                    "field_mapping/enum_mapping，仅提取事实/字段/指标"]
    rows = _rows(
        "SELECT service_id, service_name, database_type, status "
        "  FROM analytics.mcp_service WHERE service_name=%s "
        " ORDER BY service_id" % _q(name))
    if not rows:
        # WeKnora display names may normalize underscores; exact normalized
        # match only, never fuzzy guessing.
        normalized = re.sub(r"[^a-z0-9]", "", name.lower())
        rows = _rows(
            "SELECT service_id, service_name, database_type, status "
            "  FROM analytics.mcp_service "
            " WHERE lower(replace(service_name, '_', ''))=%s "
            " ORDER BY service_id" % _q(normalized))
    active = [row for row in rows if _s(row.get("status")) == "active"]
    if len(active) == 1:
        return active[0], []
    if not active:
        return {}, ["service_not_found: analytics.mcp_service 没有 active 的 "
                    "service_name=%s；本次不写 field_mapping/enum_mapping" % name]
    return {}, ["service_ambiguous: service_name=%s 匹配多个 active 服务；"
                "本次不写 field_mapping/enum_mapping" % name]


def _synthetic_scenario(source_sql: str, service_name: str = "",
                        service: dict | None = None) -> dict:
    """source_sql 直接提取用的内存场景：不落库、不生成场景页、不写 scenario_fact。"""
    service = service or {}
    return {
        "scenario_id": "", "name": "", "status": "active",
        "service_id": _s(service.get("service_id")),
        "service_status": _s(service.get("status")),
        "service_name": _s(service.get("service_name")) or _s(service_name).strip(),
        "database_type": _s(service.get("database_type")),
        "source_sql": _s(source_sql), "sql_semantics": {},
        "synthetic": True,
    }


def _preflight(scenario: dict, scenario_facts: list,
               mapping_service_id: str = "") -> tuple[dict, list]:
    service_id = _s(scenario.get("service_id"))
    checks = {
        "scenario_exists": bool(scenario),
        "scenario_active": _s(scenario.get("status")) == "active",
        "service_present": bool(service_id),
        "service_active": _s(scenario.get("service_status")) == "active",
        "scenario_sql_present": bool(_s(scenario.get("source_sql")).strip()),
        "service_match": not mapping_service_id or mapping_service_id == service_id,
    }
    binding_checks = []
    for fact in scenario_facts:
        binding = _active_binding(_s(fact.get("fact_id")), service_id)
        binding_checks.append({"fact_id": fact.get("fact_id"),
                               "bound": bool(binding),
                               "binding_id": _s(binding.get("binding_id")),
                               "action": "reuse" if binding else "create"})
    checks["fact_bindings"] = (all(x["bound"] for x in binding_checks)
                               if binding_checks else True)
    checks["fact_binding_checks"] = binding_checks
    checks["binding_actions"] = [x for x in binding_checks if not x["bound"]]
    blocking = []
    if not scenario:
        blocking.append({"kind": "scenario_not_found"})
        return checks, blocking
    if not checks["scenario_active"]:
        blocking.append({"kind": "scenario_inactive",
                         "scenario_id": scenario.get("scenario_id")})
    if not checks["service_present"]:
        blocking.append({"kind": "scenario_service_missing"})
    elif not checks["service_active"]:
        blocking.append({"kind": "scenario_service_inactive",
                         "service_id": service_id})
    if not checks["scenario_sql_present"]:
        blocking.append({"kind": "scenario_sql_missing"})
    if not checks["service_match"]:
        blocking.append({"kind": "service_mismatch",
                         "scenario_service_id": service_id,
                         "mapping_service_id": mapping_service_id})
    return checks, blocking


def _plan_core(scenario_id: str = "", fact_id: str = "", answers: dict | None = None,
               mapping_service_id: str = "", scenario_ids: list | None = None,
               fact_table: Any = None, dimension_tables: Any = None,
               decisions: dict | None = None, supplements: dict | None = None,
               field_scope: str = "sql", described_tables: Any = None,
               source_sql: str = "", service_name: str = "") -> dict:
    ids = _scenario_id_list(scenario_id, scenario_ids)
    source_sql = _s(source_sql)
    # source_sql 直接提取：没有已保存场景，用内存 synthetic scenario；不写
    # scenario/scenario_fact、不生成场景页，也不要求外部 service_id。
    synthetic = bool(source_sql.strip()) and not ids
    if not ids and not synthetic:
        return {"ok": False, "error": "invalid_argument", "scenario_id": "",
                "scenario_ids": [], "mode": "scenario",
                "hint": "必须提供 scenario_id/scenario_ids，或 source_sql 直接提取"}
    mode = "source_sql" if synthetic else "scenario"
    # 同时给 scenario_id 与 source_sql 时以已保存场景为准；明确告警，不静默。
    ignored_source_sql = bool(ids and source_sql.strip())
    keys = ids or [""]
    scenarios: dict[str, dict] = {}
    source_warnings: list[str] = []
    if synthetic:
        service, source_warnings = _source_service(service_name)
        scenarios[""] = _synthetic_scenario(source_sql, service_name, service)
    else:
        missing = []
        for sid in ids:
            scenario = _load_scenario(sid)
            if scenario:
                scenarios[sid] = scenario
            else:
                missing.append(sid)
        if missing:
            return {"ok": False, "error": "scenario_not_found",
                    "scenario_id": ids[0], "scenario_ids": ids,
                    "mode": mode, "missing_scenario_ids": missing,
                    "hint": "先调用 scenario_lookup(scenario_id=...) 确认场景存在"}
    scenarios_list = [scenarios[sid] for sid in keys]
    user_answers, user_decisions, ignored_user = _split_inputs(
        answers, decisions, supplements)
    base_by_sid: dict[str, dict] = {}
    base_answers: dict = {}
    ignored_base: set[str] = set()
    legacy_answers_ignored: list[str] = []
    for sid in keys:
        semantics = scenarios[sid].get("sql_semantics") or {}
        # Legacy sql_semantics.answers is deliberately ignored after migration.
        # Only field_comments is a supported persisted semantic supplement.
        if isinstance(semantics, dict) and semantics.get("answers"):
            legacy_answers_ignored.append(sid)
        raw = {}
        if isinstance(semantics, dict) and isinstance(
                semantics.get("field_comments"), dict):
            raw = {"field_comments": semantics.get("field_comments")}
        clean_base, ignored = _clean_answers(raw)
        base_by_sid[sid] = clean_base
        base_answers = _merge_answers(base_answers, clean_base)
        ignored_base.update(ignored)
    answers = _apply_field_comments(
        _merge_answers(base_answers, user_answers))
    ignored_answers = sorted(ignored_base | set(ignored_user))
    decisions = user_decisions
    used_decisions: set[str] = set()
    resolved_question_ids: set[str] = set()
    rejected_decisions: list[dict] = []
    decision_errors: list[dict] = []
    checks_list, blocking, facts_by_sid = [], [], {}
    if synthetic:
        scenario = scenarios[""]
        checks_list = [{"mode": "source_sql", "scenario_exists": False,
                        "source_sql_present": bool(source_sql.strip()),
                        "service_present": bool(_s(scenario.get("service_id"))),
                        "service_active": _s(scenario.get("service_status")) == "active",
                        "service_name": _s(scenario.get("service_name")),
                        "binding_actions": []}]
        facts_by_sid[""] = []
    else:
        for sid in ids:
            scenario_facts = _scenario_facts(sid)
            facts_by_sid[sid] = scenario_facts
            checks, part_blocking = _preflight(scenarios[sid], scenario_facts,
                                               mapping_service_id)
            if len(ids) > 1:
                checks = dict(checks, scenario_id=sid)
            checks_list.append(checks)
            for item in part_blocking:
                item = dict(item)
                if len(ids) > 1:
                    item.setdefault("scenario_id", sid)
                blocking.append(item)
    scenario_facts, seen_facts = [], set()
    for sid in keys:
        for fact in facts_by_sid.get(sid) or []:
            fact_id_value = _s(fact.get("fact_id"))
            if fact_id_value and fact_id_value not in seen_facts:
                seen_facts.add(fact_id_value)
                scenario_facts.append(fact)
    catalog = _load_catalog()
    parsed_by_sid: dict[str, dict] = {}
    for sid in keys:
        parsed = ke_semantic_sql.parse_sql(_s(scenarios[sid].get("source_sql")))
        parsed_by_sid[sid] = parsed
        if not parsed.get("ok"):
            blocking.append({"kind": "sql_unsupported",
                             "unsupported": parsed.get("unsupported"),
                             **({"scenario_id": sid} if sid else {})})

    def _part_for(sid: str, target_id: str = "") -> dict | None:
        parsed = parsed_by_sid.get(sid) or {}
        if not parsed.get("ok"):
            return None
        part = _analyze(parsed, catalog, target_id or fact_id, fact_table,
                        dimension_tables, scenario_id=sid)
        part["declared_grain"] = _declared_grain(
            _s(scenarios[sid].get("source_sql")))
        return part

    parts = [part for part in (_part_for(sid) for sid in keys) if part]
    analysis = _merge_analyses(parts) if parts else {
        "scenario_id": "", "parsed": {"group_by": [], "tables": []},
        "tables": [], "metrics": [], "fields": [], "measure_columns": {},
        "dimension_links": [], "unknown": [], "warnings": [], "fact_tables": [],
        "dimension_tables": [], "primary_fact_table": [], "table_grains": {},
        "fact_table_overrides": [], "declared_grain": [], "grain_payload": {}}
    answers_context = {"base_by_sid": base_by_sid, "user": answers}
    analysis["answers_context"] = answers_context
    target, target_source = (None, "")
    linked_fact_ids = {_s(f.get("fact_id")) for f in scenario_facts
                       if _s(f.get("fact_id"))}
    if len(ids) > 1 and len(linked_fact_ids) > 1 and not fact_id:
        target, target_source = {}, "ambiguous"
    elif parts:
        target, target_source = _resolve_target(
            analysis, catalog, scenario_facts, fact_id)
        if target and (answers.get("fact") or {}).get("create"):
            target, target_source = None, "create"
        if target_source == "explicit_missing" and fact_table:
            target, target_source = None, "create"
        if target and not fact_id:
            # 重新分析一次：count(*) 之类没有显式列时，来源列按目标事实的主表粒度键补
            parts = [part for part in
                     (_part_for(sid, _s(target.get("fact_id"))) for sid in keys) if part]
            analysis = _merge_analyses(parts)
            analysis["answers_context"] = answers_context
    if target_source == "ambiguous":
        qid = _qid("fact_selection", "fact:selection")
        option, value = _decision_choice(decisions, qid)
        if option:
            used_decisions.add(qid)
            if option.startswith("select:"):
                chosen = catalog["facts_by_id"].get(option.split(":", 1)[1]) or {}
                if chosen:
                    target, target_source = chosen, "decision"
                else:
                    decision_errors.append({"question_id": qid, "option": option,
                                            "error": "fact_not_found"})
            elif option == "create":
                target, target_source = None, "create"
            elif option == "reject":
                rejected_decisions.append({"question_id": qid, "option": option,
                                           "kind": "fact_selection"})
            else:
                decision_errors.append({"question_id": qid, "option": option,
                                        "error": "invalid_option"})
    grain_qid = _qid("fact_creation_required", "fact:create")
    grain_option, _grain_value = _decision_choice(decisions, grain_qid)
    if target and grain_option:
        used_decisions.add(grain_qid)
        if grain_option == "reject":
            rejected_decisions.append({"question_id": grain_qid,
                                       "option": grain_option,
                                       "kind": "fact_creation_required"})
        elif grain_option == "create":
            target, target_source = None, "create"
        else:
            decision_errors.append({"question_id": grain_qid,
                                    "option": grain_option,
                                    "error": "invalid_option"})
    fact_catalog = _load_fact_catalog(_s(target.get("fact_id"))) if target else {
        "base_metrics": [], "derived_metrics": [], "fact_fields": [],
        "mappings": [], "fact_dimensions": [], "by_semantic": {}}
    if len(ids) > 1:
        analysis["grain_payload"] = _batch_grain(parts, catalog, target, fact_catalog)
    measure_columns = dict(analysis.get("measure_columns") or {})
    measure_columns.update(_catalog_measure_columns(fact_catalog))
    analysis["measure_columns"] = measure_columns
    role_plan = _field_role_plan(
        measure_columns, fact_catalog, decisions, used_decisions,
        resolved_question_ids, rejected_decisions, decision_errors,
        answers=answers)
    matched = _match_existing(analysis, catalog, fact_catalog)
    label_usage: set[str] = set()
    field_scope = _s(field_scope or "sql").lower()
    field_plan = {"new_candidates": [], "questions": [], "suggestions": [],
                  "actions": [], "blocking": [], "errors": []}
    if field_scope not in ("sql", "fact_table"):
        field_plan["blocking"].append({"kind": "invalid_field_scope",
                                       "field_scope": field_scope,
                                       "hint": "field_scope 只能是 sql 或 fact_table"})
    elif field_scope == "fact_table":
        scenario_services = {_s(scenarios[sid].get("service_name"))
                             for sid in keys if _s(scenarios[sid].get("service_name"))}
        field_plan = _fact_table_field_plan(
            analysis.get("fact_tables") or [], described_tables, fact_catalog,
            answers, ids, decisions, used_decisions, resolved_question_ids,
            rejected_decisions, decision_errors, matched,
            service_name=(next(iter(scenario_services))
                          if len(scenario_services) == 1 else ""),
            measure_columns=measure_columns, label_usage=label_usage)
        # New fields are fed into the normal fact_field pipeline only after the
        # comment gate above; SQL-discovered candidates keep their role/alias.
        if field_plan.get("new_candidates"):
            matched["missing"]["fact_fields"] = (
                list(field_plan["new_candidates"])
                + list(matched["missing"].get("fact_fields") or []))
        drop_ids = {id(c) for c in field_plan.get("drop_sql_candidates") or []}
        if drop_ids:
            matched["missing"]["fact_fields"] = [
                c for c in matched["missing"].get("fact_fields") or []
                if id(c) not in drop_ids]
    # Metric-conflict decisions are applied before action generation: keep existing
    # means skip the conflicting new candidates; reject remains an open blocker.
    for conflict in _metric_conflicts(analysis.get("metrics")):
        qid = _qid("metric_conflict", _s(conflict.get("target")))
        option, _value = _decision_choice(decisions, qid)
        if not option:
            continue
        used_decisions.add(qid)
        if option == "keep_existing":
            resolved_question_ids.add(qid)
            codes = {_s(c) for c in conflict.get("codes") or [] if _s(c)}
            label = _norm(conflict.get("label"))
            for key in ("base_metrics", "derived_metrics"):
                matched["missing"][key] = [
                    c for c in matched["missing"].get(key) or []
                    if _s(c.get("code")) not in codes
                    and _norm(c.get("label") or c.get("alias") or c.get("code")) != label
                ]
        elif option == "reject":
            rejected_decisions.append({"question_id": qid, "option": option,
                                       "kind": "metric_conflict"})
        else:
            decision_errors.append({"question_id": qid, "option": option,
                                    "error": "invalid_option"})
    primary_scenario = scenarios[keys[0]]
    facts_part = _fact_actions(primary_scenario, catalog, analysis, target,
                               target_source, fact_catalog, answers,
                               scenarios=scenarios_list, explicit_fact_id=fact_id,
                               grain_payload=analysis.get("grain_payload"),
                               decisions=decisions, synthetic=synthetic)
    metrics_part = _metric_actions(primary_scenario, catalog, analysis, target,
                                   facts_part["plan"], fact_catalog, answers,
                                   matched, scenarios=scenarios_list,
                                   label_usage=label_usage)
    synonym_part = _synonym_plan(fact_catalog, answers, facts_part["plan"],
                                 matched)
    actions = (facts_part["actions"] + metrics_part["actions"]
               + role_plan.get("actions", [])
               + field_plan.get("actions", [])
               + synonym_part.get("actions", []))
    questions = _decorate_questions(
        _metric_conflicts(analysis.get("metrics"))
        + facts_part["questions"] + metrics_part["questions"]
        + role_plan.get("questions", [])
        + field_plan.get("questions", []))
    # Some metric conflicts are produced by _metric_actions (existing code conflicts),
    # not only by _metric_conflicts(analysis); resolve those decisions here too.
    for q in list(questions):
        if _s(q.get("kind")) != "metric_conflict":
            continue
        qid = _s(q.get("id"))
        if qid in used_decisions:
            continue
        option, _value = _decision_choice(decisions, qid)
        if not option:
            continue
        used_decisions.add(qid)
        if option in ("keep_existing", "ignore"):
            resolved_question_ids.add(qid)
        elif option == "reject":
            rejected_decisions.append({"question_id": qid, "option": option,
                                       "kind": "metric_conflict"})
        else:
            decision_errors.append({"question_id": qid, "option": option,
                                    "error": "invalid_option"})
    # field_comment is a non-blocking prompt: ignore hides it; the normal path
    # is to provide field_comments and re-plan so the prompt disappears.
    for q in list(questions):
        if _s(q.get("kind")) != "field_comment":
            continue
        qid = _s(q.get("id"))
        option, _value = _decision_choice(decisions, qid)
        if not option:
            continue
        used_decisions.add(qid)
        if option == "ignore":
            resolved_question_ids.add(qid)
        else:
            decision_errors.append({"question_id": qid, "option": option,
                                    "error": "invalid_option"})
    resolved_questions = [q for q in questions if q["id"] in resolved_question_ids]
    questions = [q for q in questions if q["id"] not in resolved_question_ids]
    labels_applied, labels_unapplied = _label_report(
        answers, label_usage, matched, fact_catalog)
    label_suggestions = [{
        "kind": "label_ignored", "blocking": False,
        "target": "label:%s" % item["key"], "code": item["key"],
        "reason": item["reason"],
        "prompt": "labels「%s」未写入（%s）；labels 只给新对象取主名称，"
                  "已有对象请用 aliases/synonyms 写 synonyms"
                  % (item["key"], item["reason"]),
    } for item in labels_unapplied]
    suggestions = _decorate_questions(
        (facts_part.get("suggestions") or [])
        + (metrics_part.get("suggestions") or [])
        + (role_plan.get("suggestions") or [])
        + (field_plan.get("suggestions") or [])
        + (synonym_part.get("suggestions") or [])
        + label_suggestions)
    # A decision for a non-blocking suggestion may explicitly ignore it.
    suggestion_ids = {q["id"] for q in suggestions}
    for qid, decision in decisions.items():
        option, _value = _decision_choice({qid: decision}, qid)
        if qid in suggestion_ids and option == "ignore":
            used_decisions.add(qid)
            suggestions = [q for q in suggestions if q["id"] != qid]
    rejected_ids = {_s(x.get("question_id")) for x in rejected_decisions}
    rejected_questions = []
    for item in rejected_decisions:
        qid = _s(item.get("question_id"))
        question = next((q for q in questions if q["id"] == qid), {})
        rejected_questions.append(dict(
            question or {"id": qid, "kind": item.get("kind")},
            status="rejected", decision=item.get("option")))
    questions = [q for q in questions if q["id"] not in rejected_ids]
    unused_decisions = sorted(set(decisions) - used_decisions)
    for item in unused_decisions:
        decision_errors.append({"question_id": item, "error": "unknown_question"})
    blocking = (blocking + facts_part["blocking"] + metrics_part["blocking"]
                + (role_plan.get("blocking") or [])
                + (field_plan.get("blocking") or []))
    if decision_errors:
        blocking.extend(dict(x, kind="invalid_decision") for x in decision_errors)
    if rejected_questions:
        blocking.append({"kind": "question_rejected",
                         "question_ids": [q["id"] for q in rejected_questions]})
    ok = bool(parts) and not blocking
    blocking_questions = [q for q in questions if q.get("blocking", True)]
    ready = ok and not blocking_questions
    plan_fact = facts_part["plan"]
    services = list(dict.fromkeys(
        [_s(s.get("service_id")) for s in scenarios_list if _s(s.get("service_id"))]
        + [_s(b.get("service_id")) for b in plan_fact.get("bindings") or []
           if _s(b.get("service_id"))]))
    sql_hashes = {sid: (parsed_by_sid.get(sid) or {}).get("sql_hash")
                  for sid in keys}
    # plan_id 是“防陈旧写计划”指纹：只覆盖 apply 实际会写的有效计划
    # （场景 SQL hash、事实、字段/指标结构、动作），不是语义模型。
    # answers/digests 明确不参与哈希：补一条不影响动作的说明不应让已确认计划失效。
    payload = {
        "version": 1,
        "scenario_ids": ids,
        "sql_hashes": sql_hashes,
        "fact_id": plan_fact.get("fact_id"),
        "plan_fact": plan_fact,
        "actions": actions,
    }
    plan_id = hashlib.sha256(
        _canonical_json(payload).encode("utf-8")).hexdigest()[:32]
    optional_questions = (suggestions
                          + [q for q in questions if not q.get("blocking", True)])
    # 场景侧语义原文（含 field_comments/definitions）单独留审计指纹，与 answers_digest 区分。
    scenario_semantics = {}
    for sid in keys:
        value = scenarios[sid].get("sql_semantics")
        if value:
            scenario_semantics[sid] = value
    # 审计 fingerprint：supplements/decisions 只审计，不参与 plan_id。
    answers_digest = _digest(answers)
    user_answers_digest = _digest(user_answers)
    supplements_digest = answers_digest
    decisions_digest = _digest(user_decisions)
    scenario_semantics_digest = _digest(scenario_semantics)
    decisions_applied = [
        {"question_id": item.get("question_id"), "option": item.get("option")}
        for item in rejected_decisions
    ] + [{"question_id": qid, "option": _decision_choice(decisions, qid)[0]}
         for qid in sorted(used_decisions - {x.get("question_id")
                                             for x in rejected_decisions})]
    plan_inputs = {
        "mode": mode,
        "scenario_ids": ids,
        "fact_id": _s(fact_id),
        "mapping_service_id": _s(mapping_service_id),
        "service_name": _s(service_name),
        "source_sql_hash": sql_hashes.get("", "") if synthetic else "",
        "fact_table": analysis.get("fact_table_overrides") or [],
        "dimension_tables": _table_overrides(dimension_tables, "dimension"),
        "sql_hash": sql_hashes,
        "target_fact_id": _s(plan_fact.get("fact_id")),
        "field_scope": field_scope,
        "described_tables": (described_tables
                             if isinstance(described_tables, (dict, list)) else None),
    }
    table_roles = {}
    for table in analysis.get("tables") or []:
        key = "%s.%s" % (_s(table.get("schema")), _s(table.get("table")))
        table_roles[key] = {"role": table.get("role"),
                            "role_source": table.get("role_source"),
                            "fact_role": table.get("fact_role")}
    joins = []
    for parsed in parsed_by_sid.values():
        joins.extend(parsed.get("joins") or [])
    if blocking_questions:
        hint = ("有阻断问题（事实选择/建事实/指标口径冲突等）；先向用户确认，不要猜。"
                "缺中文名/枚举的可选补充项不阻断。")
    elif not ready:
        hint = "前置条件未通过；先修复 blocking 项，不要继续写库。"
    elif optional_questions:
        hint = ("计划可 apply；非阻断补充项：%s（field_comment 用 field_comments 补；"
                "其余已用 SQL alias/列名/物理值兜底，可稍后补）"
                % "、".join(sorted({_s(q.get("kind"))
                                    for q in optional_questions})))
    else:
        hint = "语义层已完整；可先 dry_run 预览 diff，再 confirm=true apply。"
    if synthetic:
        hint = ("source_sql 直接提取（未保存场景、不写 scenario_fact、不生成场景页）："
                + hint)
        if source_warnings:
            hint += "；服务提示：" + "；".join(source_warnings)
    elif ignored_source_sql:
        hint += "；同时给了 scenario_id 与 source_sql，已按已保存场景提取（source_sql 未使用）"
    return {
        "ok": ok, "mode": mode,
        "scenario_id": ids[0] if ids else "", "scenario_ids": ids,
        "scenario": {"name": primary_scenario.get("name"),
                     "service_id": primary_scenario.get("service_id"),
                     "service_name": primary_scenario.get("service_name"),
                     "database_type": primary_scenario.get("database_type"),
                     "source_sql": primary_scenario.get("source_sql"),
                     "mode": mode,
                     "synthetic": synthetic},
        "scenarios": [{"scenario_id": sid,
                       "name": scenarios[sid].get("name"),
                       "service_id": scenarios[sid].get("service_id"),
                       "sql_hash": (parsed_by_sid.get(sid) or {}).get("sql_hash")}
                      for sid in ids],
        "preflight": (checks_list[0] if len(keys) == 1
                      else {"ok": not blocking, "scenarios": checks_list}),
        "blocking": blocking,
        "sql": {"hash": (parsed_by_sid.get(keys[0]) or {}).get("sql_hash"),
                "hashes": {sid: (parsed_by_sid.get(sid) or {}).get("sql_hash")
                           for sid in keys},
                "unsupported": [p.get("unsupported") for p in parsed_by_sid.values()
                                if not p.get("ok")],
                "tables": analysis["tables"], "joins": joins},
        "table_roles": table_roles,
        "target_fact": ({"fact_id": target.get("fact_id"),
                         "code": target.get("code"),
                         "name": target.get("name"),
                         "tables": [[t.get("source_schema"), t.get("source_table")]
                                    for t in target.get("tables") or []]}
                        if target else None),
        "field_scope": field_scope,
        "target_source": target_source, "grain": facts_part.get("grain"),
        "coverage": matched["covered"], "missing": matched["missing"],
        "questions": questions, "suggestions": suggestions,
        "resolved_questions": resolved_questions,
        "rejected_questions": rejected_questions,
        "decisions_applied": decisions_applied,
        "decision_errors": decision_errors,
        "unused_decisions": unused_decisions,
        "ready_to_apply": ready,
        "question_counts": {"blocking": len(blocking_questions),
                            "optional": len(optional_questions)},
        "plan": plan_fact, "actions": actions,
        "warnings": (analysis.get("warnings") or [])
                    + [{"kind": "source_sql_service_unresolved", "detail": text}
                       for text in source_warnings]
                    + ([{"kind": "source_sql_ignored",
                         "detail": "同时给了 scenario_id 与 source_sql；按已保存场景提取"}]
                       if ignored_source_sql else []),
        "ignored_answers": ignored_answers, "services": services,
        "service": {"service_id": primary_scenario.get("service_id"),
                    "service_name": primary_scenario.get("service_name"),
                    "database_type": primary_scenario.get("database_type"),
                    "resolved": bool(primary_scenario.get("service_id"))},
        "explicit_field_roles": role_plan.get("explicit") or [],
        "labels_applied": labels_applied,
        "labels_unapplied": labels_unapplied,
        "aliases_applied": synonym_part.get("applied") or [],
        "aliases_unresolved": synonym_part.get("unresolved") or [],
        # 保存场景是独立动作：这里只回传可复用的 scenario_save 入参，不调用它。
        "scenario_save_args": ({"source_sql": source_sql,
                                "service_name": _s(service_name),
                                "fact_id": _s(plan_fact.get("fact_id"))}
                               if synthetic else None),
        "plan_id": plan_id,
        "plan_inputs": plan_inputs,
        "plan_answers": user_answers, "plan_supplements": user_answers,
        "plan_decisions": user_decisions,
        "legacy_answers_ignored": legacy_answers_ignored,
        "answers_digest": answers_digest,
        "supplements_digest": supplements_digest,
        "decisions_digest": decisions_digest,
        "user_answers_digest": user_answers_digest,
        "scenario_semantics_digest": scenario_semantics_digest,
        "hint": hint,
    }


def scenario_semantic_plan(scenario_id: str = "", fact_id: str = "",
                           answers: dict | None = None,
                           mapping_service_id: str = "",
                           scenario_ids: list | None = None,
                           fact_table: Any = None,
                           dimension_tables: Any = None,
                           decisions: dict | None = None,
                           supplements: dict | None = None,
                           field_scope: str = "sql",
                           described_tables: Any = None,
                           source_sql: str = "",
                           service_name: str = "") -> dict:
    """只读计划：SQL 表/列 → 现有语义层差异 + 确认问题 + 待执行动作。

    `scenario_ids` 批量时一次合并分析、一个 plan_id；`scenario_id` 保持向后兼容。
    也可**不带 scenario_id**，直接传 `source_sql`（可选 `fact_id` / `fact_table` /
    `service_name`）：构造内存 synthetic scenario 直接提取语义层，不写
    scenario/scenario_fact、不生成场景页；保存场景请另行调用 `scenario_save`。
    `plan_id` 是**有效写计划**的防陈旧指纹（SQL hash / 事实 / 字段指标 / actions），
    不是语义模型；`answers_digest` / `supplements_digest` / `decisions_digest`
    等是审计指纹，不参与 plan_id。`plan_supplements` / `plan_decisions` 是本次
    clean 后的调用方输入，apply 应原样复用。旧场景 `sql_semantics.answers` 不再读取。
    `field_scope="fact_table"` 需要 `described_tables`（场景绑定 MCP 的 describe_table
    原始结果）；无 comment 的新字段只产生非阻断 field_comment question。
    `supplements.labels` 只接受主名称字符串；已有对象同义词用 `aliases`/`synonyms`。
    """
    if not _scenario_id_list(scenario_id, scenario_ids) \
            and not _s(source_sql).strip():
        return {"ok": False, "error": "invalid_argument", "mode": "scenario",
                "hint": "必须提供 scenario_id/scenario_ids，或 source_sql 直接提取"}
    return _plan_core(scenario_id, fact_id, answers, mapping_service_id,
                      scenario_ids, fact_table, dimension_tables,
                      decisions=decisions, supplements=supplements,
                      field_scope=field_scope,
                      described_tables=described_tables,
                      source_sql=source_sql, service_name=service_name)


def scenario_semantic_validate(scenario_id: str = "",
                               mapping_service_id: str = "",
                               scenario_ids: list | None = None,
                               fact_table: Any = None,
                               dimension_tables: Any = None) -> dict:
    """只读前置校验：场景 active、service active、SQL 可解析。

    缺失 binding 不再阻断：返回 `binding_actions[].action=create`，由 plan/apply 补齐。
    **不执行 SQL**：返回 `sql_executed=false` / `requires_run_select=true`，调用方
    必须用场景绑定服务的 `run_select` 实际执行 source_sql，失败即停。
    """
    ids = _scenario_id_list(scenario_id, scenario_ids)
    if not ids:
        return {"ok": False, "error": "invalid_argument",
                "hint": "必须提供 scenario_id 或 scenario_ids"}
    catalog = _load_catalog()
    results, blocking = [], []
    for sid in ids:
        scenario = _load_scenario(sid)
        if not scenario:
            item = {"ok": False, "scenario_id": sid,
                    "error": "scenario_not_found",
                    "preflight": {}, "blocking": [{"kind": "scenario_not_found"}],
                    "sql_ok": False, "sql_executed": False,
                    "requires_run_select": True, "unsupported": [], "tables": [],
                    "facts": [], "binding_actions": []}
            results.append(item)
            blocking.append({"kind": "scenario_not_found", "scenario_id": sid})
            continue
        facts = _scenario_facts(sid)
        checks, part_blocking = _preflight(scenario, facts, mapping_service_id)
        # WeKnora platform lookup is optional convenience for the agent's
        # tool prefix. It is not an execution dependency and must not block
        # semantic extraction: SQL is executed by the agent, not by bodhi.
        platform = _platform_service_meta(scenario.get("service_name"))
        parsed = ke_semantic_sql.parse_sql(_s(scenario.get("source_sql")))
        analysis = (_analyze(parsed, catalog, fact_table=fact_table,
                             dimension_tables=dimension_tables, scenario_id=sid)
                    if parsed.get("ok") else {"tables": []})
        item = {
            "ok": not part_blocking and bool(parsed.get("ok")),
            "scenario_id": sid, "preflight": checks,
            "blocking": part_blocking, "sql_ok": bool(parsed.get("ok")),
            "sql_executed": False, "requires_run_select": True,
            "unsupported": parsed.get("unsupported") or [],
            "tables": analysis.get("tables") or [],
            "binding_actions": checks.get("binding_actions") or [],
            "service": {
                "service_name": scenario.get("service_name"),
                "database_type": scenario.get("database_type"),
                "status": scenario.get("service_status"),
            },
            "mcp_service_name": platform.get("mcp_service_name", ""),
            "required_sql_tool_prefix": platform.get("required_sql_tool_prefix", ""),
            "facts": facts,
        }
        results.append(item)
        for entry in part_blocking:
            entry = dict(entry)
            if len(ids) > 1:
                entry.setdefault("scenario_id", sid)
            blocking.append(entry)
    if len(ids) == 1:
        out = dict(results[0], scenario_ids=ids)
        prefix = _s(out.get("required_sql_tool_prefix"))
        out["hint"] = ("静态前置校验通过；**未执行 SQL**。下一步用绑定 MCP 服务 "
                       "%srun_select(sql=source_sql, max_rows=1) 实际执行"
                       "（不要传 analytics service_id；外部 MCP 使用自身配置），"
                       "失败即停；成功后调用 scenario_semantic_plan" % prefix
                       if prefix else
                       "静态前置校验通过；**未执行 SQL**。下一步用场景绑定的 MCP 工具 "
                       "run_select(sql=source_sql, max_rows=1) 实际执行"
                       "（不要传 analytics service_id），失败即停；成功后调用 "
                       "scenario_semantic_plan") if out["ok"] \
            else "静态前置校验未通过；先修复 blocking 项，不要继续提取语义层"
        return out
    tables, seen = [], set()
    for item in results:
        for table in item.get("tables") or []:
            key = tuple(table.get("table_key") or [])
            if key not in seen:
                seen.add(key)
                tables.append(table)
    return {
        "ok": all(item["ok"] for item in results),
        "scenario_id": ids[0], "scenario_ids": ids,
        "blocking": blocking, "sql_ok": all(item["sql_ok"] for item in results),
        "sql_executed": False, "requires_run_select": True,
        "unsupported": [x for item in results for x in item.get("unsupported") or []],
        "tables": tables,
        "binding_actions": [x for item in results
                            for x in item.get("binding_actions") or []],
        "scenarios": results,
        "hint": ("静态前置校验通过；**未执行 SQL**。下一步用各场景绑定的 MCP 工具 "
                 "run_select(sql=source_sql) 实际执行（不要传 analytics service_id），"
                 "失败即停；成功后调用一次批量 "
                 "scenario_semantic_plan(scenario_ids=[...])") if not blocking
        else "静态前置校验未通过；先修复 blocking 项，不要继续提取语义层",
    }





# ---------------------------------------------------------------------------
# 写入：唯一入口（confirm + plan_id + 事务）
# ---------------------------------------------------------------------------
def _lit(value: Any) -> str:
    return ke_db.sql_str(_s(value))


def _jsonb(value: Any) -> str:
    return _lit(json.dumps(value, ensure_ascii=False)) + "::jsonb"


def _action_sql(action: dict) -> str:
    """把一个动作翻成幂等 upsert / update 语句。"""
    kind = _s(action.get("kind"))
    data = action.get("data") or {}
    if kind == "fact_create":
        return (
            "INSERT INTO analytics.fact "
            "(fact_id, code, name, description, grain, status) VALUES "
            "(%s, %s, %s, %s, %s, 'active') "
            "ON CONFLICT (fact_id) DO UPDATE SET code=EXCLUDED.code, "
            "name=EXCLUDED.name, description=EXCLUDED.description, "
            "grain=EXCLUDED.grain, status=EXCLUDED.status;"
            % (_lit(data.get("fact_id")), _lit(data.get("code")),
               _lit(data.get("name")), _lit(data.get("description")),
               _lit(data.get("grain"))))
    if kind == "fact_update":
        fields = []
        for column in ("name", "description", "grain"):
            if column in data:
                fields.append("%s=%s" % (column, _lit(data.get(column))))
        return ("UPDATE analytics.fact SET %s WHERE fact_id=%s;"
                % (", ".join(fields), _lit(data.get("fact_id"))))
    if kind == "fact_table":
        return (
            "INSERT INTO analytics.fact_table "
            "(fact_id, table_id, source_schema, source_table, role, "
            " grain_keys, sort_order, status) VALUES "
            "(%s, %s, %s, %s, %s, %s, %d, 'active') "
            "ON CONFLICT (fact_id, table_id) DO UPDATE SET "
            "source_schema=EXCLUDED.source_schema, "
            "source_table=EXCLUDED.source_table, "
            "role=EXCLUDED.role, grain_keys=EXCLUDED.grain_keys, "
            "sort_order=EXCLUDED.sort_order, status=EXCLUDED.status;"
            % (_lit(data.get("fact_id")), _lit(data.get("table_id")),
               _lit(data.get("source_schema")), _lit(data.get("source_table")),
               _lit(_table_role(data)),
               _jsonb(data.get("grain_keys") or []),
               int(data.get("sort_order") or 0)))
    if kind == "binding":
        return (
            "INSERT INTO analytics.binding "
            "(binding_id, object_type, object_id, service_id, binding_type, "
            " tool_name, status) VALUES "
            "(%s, 'fact', %s, %s, %s, %s, 'active') "
            "ON CONFLICT (binding_id) DO UPDATE SET "
            "object_type=EXCLUDED.object_type, object_id=EXCLUDED.object_id, "
            "service_id=EXCLUDED.service_id, binding_type=EXCLUDED.binding_type, "
            "tool_name=EXCLUDED.tool_name, status=EXCLUDED.status;"
            % (_lit(data.get("binding_id")), _lit(data.get("object_id")),
               _lit(data.get("service_id")),
               _lit(data.get("binding_type") or "self_service"),
               _lit(data.get("tool_name"))))
    if kind == "base_metric":
        measure_field = (_lit(data.get("measure_field_id"))
                         if _s(data.get("measure_field_id")) else "NULL")
        return (
            "INSERT INTO analytics.base_metric "
            "(metric_id, fact_id, code, name, description, data_type, unit, "
            " aggregation, additivity, additivity_scope, measure_field_id, "
            " measure_expression, filter_expression, filter_description, "
            " metric_grain, synonyms, sort_order, status) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
            "        %s, %s, %s, %s, %s, %d, 'active') "
            "ON CONFLICT (metric_id) DO UPDATE SET fact_id=EXCLUDED.fact_id, "
            "code=EXCLUDED.code, name=EXCLUDED.name, "
            "description=EXCLUDED.description, data_type=EXCLUDED.data_type, "
            "unit=EXCLUDED.unit, aggregation=EXCLUDED.aggregation, "
            "additivity=EXCLUDED.additivity, "
            "additivity_scope=EXCLUDED.additivity_scope, "
            "measure_field_id=EXCLUDED.measure_field_id, "
            "measure_expression=EXCLUDED.measure_expression, "
            "filter_expression=EXCLUDED.filter_expression, "
            "filter_description=EXCLUDED.filter_description, "
            "metric_grain=EXCLUDED.metric_grain, "
            "synonyms=EXCLUDED.synonyms, "
            "sort_order=EXCLUDED.sort_order, "
            "status=EXCLUDED.status;"
            % (_lit(data.get("metric_id")), _lit(data.get("fact_id")),
               _lit(data.get("code")), _lit(data.get("name")),
               _lit(data.get("description")), _lit(data.get("data_type")),
               _lit(data.get("unit")), _lit(data.get("aggregation")),
               _lit(data.get("additivity") or "additive"),
               _jsonb(data.get("additivity_scope") or {}),
               measure_field,
               _lit(data.get("measure_expression")),
               _lit(data.get("filter_expression")),
               _lit(data.get("filter_description")),
               _lit(data.get("metric_grain")),
               _jsonb(data.get("synonyms") or []),
               int(data.get("sort_order") or 0)))
    if kind == "derived_metric":
        return (
            "INSERT INTO analytics.derived_metric "
            "(metric_id, fact_id, code, name, description, expression_language, "
            " expression, unit, metric_grain, synonyms, sort_order, status) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %d, 'active') "
            "ON CONFLICT (metric_id) DO UPDATE SET fact_id=EXCLUDED.fact_id, "
            "code=EXCLUDED.code, name=EXCLUDED.name, "
            "description=EXCLUDED.description, "
            "expression_language=EXCLUDED.expression_language, "
            "expression=EXCLUDED.expression, unit=EXCLUDED.unit, "
            "metric_grain=EXCLUDED.metric_grain, "
            "synonyms=EXCLUDED.synonyms, "
            "sort_order=EXCLUDED.sort_order, status=EXCLUDED.status;"
            % (_lit(data.get("metric_id")), _lit(data.get("fact_id")),
               _lit(data.get("code")), _lit(data.get("name")),
               _lit(data.get("description")),
               _lit(data.get("expression_language") or "pseudo"),
               _lit(data.get("expression")), _lit(data.get("unit")),
               _lit(data.get("metric_grain")),
               _jsonb(data.get("synonyms") or []),
               int(data.get("sort_order") or 0)))
    if kind == "fact_field":
        return (
            "INSERT INTO analytics.fact_field "
            "(field_id, fact_id, code, name, description, data_type, role, "
            " semantic_role, unit, synonyms, is_nullable, value_domain, "
            " is_enum, sort_order, status) VALUES "
            "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %d, 'active') "
            "ON CONFLICT (field_id) DO UPDATE SET fact_id=EXCLUDED.fact_id, "
            "code=EXCLUDED.code, name=EXCLUDED.name, "
            "description=EXCLUDED.description, data_type=EXCLUDED.data_type, "
            "role=EXCLUDED.role, semantic_role=EXCLUDED.semantic_role, "
            "unit=EXCLUDED.unit, synonyms=EXCLUDED.synonyms, "
            "is_nullable=EXCLUDED.is_nullable, "
            "value_domain=EXCLUDED.value_domain, is_enum=EXCLUDED.is_enum, "
            "sort_order=EXCLUDED.sort_order, status=EXCLUDED.status;"
            % (_lit(data.get("field_id")), _lit(data.get("fact_id")),
               _lit(data.get("code")), _lit(data.get("name")),
               _lit(data.get("description")), _lit(data.get("data_type")),
               _lit(data.get("role") or "display"),
               _lit(data.get("semantic_role") or "descriptive"),
               _lit(data.get("unit")),
               _jsonb(data.get("synonyms") or []),
               "true" if data.get("is_nullable", True) else "false",
               _lit(data.get("value_domain")),
               "true" if data.get("is_enum") else "false",
               int(data.get("sort_order") or 0)))
    if kind == "fact_field_disable":
        return ("UPDATE analytics.fact_field SET status='inactive', updated_at=now() "
                "WHERE field_id=%s;" % _lit(data.get("field_id")))
    if kind == "field_mapping_disable":
        return ("UPDATE analytics.field_mapping SET status='inactive', updated_at=now() "
                "WHERE semantic_kind='non_metric_field' AND semantic_id=%s;"
                % _lit(data.get("field_id")))
    if kind == "enum_mapping_disable":
        return ("UPDATE analytics.enum_mapping SET status='inactive' "
                "WHERE semantic_kind='non_metric_field' AND semantic_id=%s;"
                % _lit(data.get("field_id")))
    if kind == "field_mapping":
        return (
            "INSERT INTO analytics.field_mapping "
            "(mapping_id, binding_id, semantic_kind, semantic_id, source_type, "
            " source_schema, source_table, source_column, data_type, aggregation, "
            " expression, sort_order, status) VALUES "
            "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %d, 'active') "
            "ON CONFLICT (binding_id, semantic_kind, semantic_id) DO UPDATE SET "
            "source_type=EXCLUDED.source_type, "
            "source_schema=EXCLUDED.source_schema, "
            "source_table=EXCLUDED.source_table, "
            "source_column=EXCLUDED.source_column, data_type=EXCLUDED.data_type, "
            "aggregation=EXCLUDED.aggregation, expression=EXCLUDED.expression, "
            "sort_order=EXCLUDED.sort_order, "
            "status=EXCLUDED.status;"
            % (_lit(data.get("mapping_id")), _lit(data.get("binding_id")),
               _lit(data.get("semantic_kind")), _lit(data.get("semantic_id")),
               _lit(data.get("source_type") or "mcp_table"),
               _lit(data.get("source_schema")), _lit(data.get("source_table")),
               _lit(data.get("source_column")), _lit(data.get("data_type")),
               _lit(data.get("aggregation")), _lit(data.get("expression")),
               int(data.get("sort_order") or 0)))
    if kind == "enum_mapping":
        return (
            "INSERT INTO analytics.enum_mapping "
            "(enum_id, binding_id, semantic_kind, semantic_id, semantic_value, "
            " semantic_label, source_schema, source_table, source_column, "
            " physical_value, status) VALUES "
            "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'active') "
            "ON CONFLICT (binding_id, semantic_kind, semantic_id, semantic_value) "
            "DO UPDATE SET semantic_label=EXCLUDED.semantic_label, "
            "source_schema=EXCLUDED.source_schema, "
            "source_table=EXCLUDED.source_table, "
            "source_column=EXCLUDED.source_column, "
            "physical_value=EXCLUDED.physical_value, status=EXCLUDED.status;"
            % (_lit(data.get("enum_id")), _lit(data.get("binding_id")),
               _lit(data.get("semantic_kind")), _lit(data.get("semantic_id")),
               _lit(data.get("semantic_value")),
               _lit(data.get("semantic_label")),
               _lit(data.get("source_schema")), _lit(data.get("source_table")),
               _lit(data.get("source_column")),
               _lit(data.get("physical_value"))))
    if kind == "fact_dimension":
        return (
            "INSERT INTO analytics.fact_dimension "
            "(fact_id, dimension_id, key_code, role, fact_key, dimension_key, "
            " join_type, status, sort_order) VALUES "
            "(%s, %s, %s, %s, %s, %s, %s, 'active', %d) "
            "ON CONFLICT (fact_id, dimension_id) DO UPDATE SET "
            "key_code=EXCLUDED.key_code, role=EXCLUDED.role, "
            "fact_key=EXCLUDED.fact_key, dimension_key=EXCLUDED.dimension_key, "
            "join_type=EXCLUDED.join_type, status=EXCLUDED.status, "
            "sort_order=EXCLUDED.sort_order;"
            % (_lit(data.get("fact_id")), _lit(data.get("dimension_id")),
               _lit(data.get("key_code")), _lit(data.get("role") or "group_by"),
               _lit(data.get("fact_key")), _lit(data.get("dimension_key")),
               _lit(data.get("join_type") or "none"),
               int(data.get("sort_order") or 0)))
    if kind == "scenario_fact":
        return (
            "INSERT INTO analytics.scenario_fact "
            "(scenario_id, fact_id, sort_order, note, status) VALUES "
            "(%s, %s, %d, %s, 'active') "
            "ON CONFLICT (scenario_id, fact_id) DO UPDATE SET "
            "sort_order=EXCLUDED.sort_order, note=EXCLUDED.note, "
            "status=EXCLUDED.status;"
            % (_lit(data.get("scenario_id")), _lit(data.get("fact_id")),
               int(data.get("sort_order") or 0), _lit(data.get("note"))))
    if kind in ("base_metric_synonyms", "derived_metric_synonyms",
                "fact_field_synonyms"):
        table, id_col = {
            "base_metric_synonyms": ("analytics.base_metric", "metric_id"),
            "derived_metric_synonyms": ("analytics.derived_metric", "metric_id"),
            "fact_field_synonyms": ("analytics.fact_field", "field_id"),
        }[kind]
        return ("UPDATE %s SET synonyms=%s::jsonb, updated_at=now() "
                "WHERE %s=%s;" % (table, _jsonb(data.get("synonyms") or []),
                                  id_col, _lit(data.get("id"))))
    return ""


def scenario_semantic_apply(scenario_id: str = "", kb_id: str = "",
                            fact_id: str = "", answers: dict | None = None,
                            plan_id: str = "", confirm: bool = False,
                            dry_run: bool = True,
                            mapping_service_id: str = "",
                            session_no: str = "",
                            scenario_ids: list | None = None,
                            fact_table: Any = None,
                            dimension_tables: Any = None,
                            decisions: dict | None = None,
                            supplements: dict | None = None,
                            field_scope: str = "sql",
                            described_tables: Any = None,
                            source_sql: str = "",
                            service_name: str = "",
                            save_scenario: bool = False,
                            scenario_name: str = "",
                            scenario_intent: str = "") -> dict:
    """确认后写入语义层（唯一写入口）。

    预览 `dry_run=true` 只需要有效 plan；真正写库才必须 `confirm=true` + `dry_run=false`。
    `decisions` 只选 plan questions 的 option；`supplements` 只放非决策语义补充。
    不接收 agent 提供的 actions；actions 只能由 plan 生成。
    `scenario_ids` 批量时一次事务写全部动作、一个 plan_id；只同步相关服务页。
    `plan_id` 只校验有效写计划；缺中文名/枚举属于 suggestions，不阻止 apply。
    `source_sql` 模式（无 scenario_id）只写 fact/field/metric/mapping：不写
    scenario/scenario_fact、不同步场景页；synonyms 动作会触发 fact 页面同步。
    """
    if not _write_enabled():
        return {"ok": False, "error": "analytics_write_disabled",
                "hint": "设置 BODHI_ANALYTICS_WRITE=1 后才允许写语义层"}
    ids = _scenario_id_list(scenario_id, scenario_ids)
    synthetic = bool(_s(source_sql).strip()) and not ids
    if (not ids and not synthetic) or not _s(plan_id).strip():
        return {"ok": False, "error": "invalid_argument",
                "hint": "plan_id 必填，且必须提供 scenario_id/scenario_ids 或 source_sql；"
                        "先调用 scenario_semantic_plan"}
    plan = _plan_core(scenario_id, fact_id, answers, mapping_service_id,
                      ids, fact_table, dimension_tables,
                      decisions=decisions, supplements=supplements,
                      field_scope=field_scope,
                      described_tables=described_tables,
                      source_sql=source_sql, service_name=service_name)
    if not plan.get("ok"):
        return {"ok": False, "error": "plan_blocked",
                "blocking": plan.get("blocking"),
                "questions": plan.get("questions"),
                "plan_id": plan.get("plan_id"),
                "hint": "计划未通过前置校验；先修复 blocking 项"}
    if not plan.get("ready_to_apply"):
        return {"ok": False, "error": "needs_confirmation",
                "questions": plan.get("questions"),
                "suggestions": plan.get("suggestions"),
                "rejected_questions": plan.get("rejected_questions"),
                "decision_errors": plan.get("decision_errors"),
                "unused_decisions": plan.get("unused_decisions"),
                "question_counts": plan.get("question_counts"),
                "plan_id": plan.get("plan_id"),
                "hint": "先用 decisions 解决 blocking questions；reject 不能 apply；"
                        "缺中文名/枚举只是 suggestions，可 apply 后补"}
    if _s(plan_id) != _s(plan.get("plan_id")):
        return {"ok": False, "error": "plan_stale",
                "expected_plan_id": plan.get("plan_id"),
                "received_plan_id": plan_id,
                "hint": "有效写计划已变化（场景 SQL/事实/字段指标/动作或 apply 参数不同）；"
                        "重新 plan 并用新 plan_id apply"}
    actions = plan.get("actions") or []
    mode = _s(plan.get("mode")) or ("source_sql" if synthetic else "scenario")
    supplement_report = {
        "labels_applied": plan.get("labels_applied") or [],
        "labels_unapplied": plan.get("labels_unapplied") or [],
        "aliases_applied": plan.get("aliases_applied") or [],
        "aliases_unresolved": plan.get("aliases_unresolved") or [],
    }
    summary = {}
    for action in actions:
        summary[action.get("kind")] = summary.get(action.get("kind"), 0) + 1
    if not actions:
        hint = "语义层已完整，没有需要写入的动作"
        if supplement_report["labels_unapplied"]:
            hint += ("；labels 未写入：%s（labels 只给新对象取主名称；"
                     "已有对象请用 aliases/synonyms）"
                     % "、".join(item.get("key", "")
                                 for item in supplement_report["labels_unapplied"]))
        if supplement_report["aliases_unresolved"]:
            hint += ("；aliases 未解析：%s"
                     % "、".join(item.get("target", "")
                                 for item in supplement_report["aliases_unresolved"]))
        return {"ok": True, "applied": False, "dry_run": bool(dry_run),
                "mode": mode,
                "plan_id": plan.get("plan_id"), "summary": {},
                "plan_decisions": plan.get("plan_decisions"),
                "plan_supplements": plan.get("plan_supplements"),
                "suggestions": plan.get("suggestions"),
                "rejected_questions": plan.get("rejected_questions"),
                "decisions_digest": plan.get("decisions_digest"),
                "supplements_digest": plan.get("supplements_digest"),
                "labels_unapplied": supplement_report["labels_unapplied"],
                "aliases_unresolved": supplement_report["aliases_unresolved"],
                "supplement_report": supplement_report,
                "hint": hint}
    # dry_run 只是预览，不需要用户确认；真正写库才要求 confirm=true。
    if dry_run:
        return {"ok": True, "applied": False, "dry_run": True, "mode": mode,
                "plan_id": plan.get("plan_id"), "summary": summary,
                "actions": actions,
                "plan_decisions": plan.get("plan_decisions"),
                "plan_supplements": plan.get("plan_supplements"),
                "suggestions": plan.get("suggestions"),
                "rejected_questions": plan.get("rejected_questions"),
                "decisions_digest": plan.get("decisions_digest"),
                "supplements_digest": plan.get("supplements_digest"),
                "labels_unapplied": supplement_report["labels_unapplied"],
                "aliases_unresolved": supplement_report["aliases_unresolved"],
                "supplement_report": supplement_report,
                "hint": "dry_run 不写库；确认后传 confirm=true、dry_run=false"}
    if not confirm:
        return {"ok": False, "error": "confirmation_required", "mode": mode,
                "plan_id": plan.get("plan_id"),
                "answers_digest": plan.get("answers_digest"),
                "supplement_report": supplement_report,
                "hint": "让用户确认 diff 后传 confirm=true"}
    statements = [sql for sql in (_action_sql(a) for a in actions) if sql]
    if len(statements) != len(actions):
        return {"ok": False, "error": "unsupported_action",
                "plan_id": plan.get("plan_id")}
    script = "BEGIN;\n" + "\n".join(statements) + "\nCOMMIT;\n"
    try:
        ke_db.psql(script, stdin=True)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "apply_failed",
                "plan_id": plan.get("plan_id"), "detail": str(exc)[:500]}
    fact = plan.get("plan") or {}
    target_fact = _s(fact.get("fact_id"))
    scenario_list = [x for x in (plan.get("scenario_ids") or ids) if _s(x)]
    primary_service = _s((plan.get("scenario") or {}).get("service_id"))
    services = [_s(x) for x in plan.get("services") or [] if _s(x)]
    dimension_ids = [
        _s(d.get("dimension_id")) for d in fact.get("fact_dimensions") or []
        if _s(d.get("dimension_id"))]
    affected = {
        "fact": [target_fact] if target_fact else [],
        "dimension": dimension_ids,
        "scenario": scenario_list,
    }
    if services:
        affected["service"] = services
    try:
        # kb_id 不再必填：给了就登记本次绑定；省略时按 kb_projection
        # 自动 fanout 到已关联的 KB（scenario 只同步显式 kb_id）。
        pages_raw = ke_analytics.sync_pages_affected(
            kb_id, affected, dry_run=False, register=bool(_s(kb_id).strip()))
        pages = {"count": pages_raw.get("count"),
                 "written": pages_raw.get("written"),
                 "kb_ids": pages_raw.get("kb_ids") or [],
                 "warnings": pages_raw.get("warnings") or [],
                 "registered": pages_raw.get("registered") or [],
                 "errors": [r for r in pages_raw.get("results") or []
                            if r.get("ok") is False][:10]}
    except Exception as exc:  # noqa: BLE001
        pages = {"error": str(exc)[:400]}
    try:
        mapping = ke_analytics.mapping_lookup("fact", target_fact, primary_service)
    except Exception as exc:  # noqa: BLE001
        mapping = {"ok": False, "error": str(exc)[:300]}
    if synthetic:
        # source_sql 模式没有场景对象：不做 scenario_lookup，也不写场景页。
        scenario_checks = []
        scenario_block = {"ok": True, "count": 0, "skipped": True,
                          "reason": "source_sql"}
    else:
        scenario_checks = []
        for sid in scenario_list:
            try:
                scenario_checks.append(ke_analytics.scenario_lookup(scenario_id=sid))
            except Exception as exc:  # noqa: BLE001
                scenario_checks.append({"ok": False, "error": str(exc)[:300]})
        scenario_block = {
            "ok": bool(scenario_checks) and all(x.get("ok") for x in scenario_checks),
            "count": sum(int(x.get("count") or 0) for x in scenario_checks),
            "error": next((x.get("error") for x in scenario_checks if x.get("error")), None),
        }
        if len(scenario_list) > 1:
            scenario_block["scenarios"] = [
                {"scenario_id": sid, "ok": check.get("ok"),
                 "count": check.get("count"), "error": check.get("error")}
                for sid, check in zip(scenario_list, scenario_checks)]
    after = _plan_core(scenario_id, fact_id, answers, mapping_service_id,
                       ids, fact_table, dimension_tables,
                       decisions=decisions, supplements=supplements,
                       field_scope=field_scope,
                       described_tables=described_tables,
                       source_sql=source_sql, service_name=service_name)
    scenario_save_result = {}
    if synthetic and save_scenario:
        if not _s(kb_id).strip():
            scenario_save_result = {
                "ok": False, "error": "kb_id_required",
                "hint": "source_sql 同时保存场景需要显式 kb_id（场景只进一个 KB）",
            }
        else:
            try:
                import ke_scenario  # noqa: PLC0415
                scenario_save_result = ke_scenario.scenario_save(
                    kb_id=kb_id,
                    name=_s(scenario_name).strip() or "SQL语义提取场景",
                    intent=_s(scenario_intent).strip(),
                    source_sql=source_sql,
                    service_name=service_name,
                    fact_id=target_fact,
                    dry_run=False, confirm=True,
                )
            except Exception as exc:  # noqa: BLE001
                scenario_save_result = {"ok": False, "error": "scenario_save_failed",
                                        "detail": str(exc)[:400]}
    return {
        "ok": True, "applied": True, "dry_run": False, "mode": mode,
        "plan_id": plan.get("plan_id"), "summary": summary,
        "plan_decisions": plan.get("plan_decisions"),
        "plan_supplements": plan.get("plan_supplements"),
        "suggestions": plan.get("suggestions"),
        "rejected_questions": plan.get("rejected_questions"),
        "decisions_digest": plan.get("decisions_digest"),
        "supplements_digest": plan.get("supplements_digest"),
        "labels_unapplied": supplement_report["labels_unapplied"],
        "aliases_unresolved": supplement_report["aliases_unresolved"],
        "supplement_report": supplement_report,
        "fact_id": target_fact, "scenario_ids": scenario_list,
        "scenario_save": scenario_save_result,
        "pages": pages,
        "validation": {
            "mapping": {"ok": mapping.get("ok"),
                        "status": mapping.get("status"),
                        "fact_tables": mapping.get("fact_tables"),
                        "mapping_error": mapping.get("mapping_error")},
            "scenario": scenario_block,
            "remaining_actions": len(after.get("actions") or []),
            "converged": not (after.get("actions") or []),
        },
        "hint": (("已写入并同步 fact 页面（source_sql 模式不生成场景页）；"
                  "请复核 fact 页与 mapping_lookup"
                  if synthetic else
                  "已写入并同步页面；请复核 fact/场景页与 mapping_lookup")
                 if (after.get("actions") or []) == [] else
                 "已写入，但重新 plan 仍有待补项；检查 answers 是否完整"),
    }

