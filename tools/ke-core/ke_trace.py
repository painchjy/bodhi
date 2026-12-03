"""指标归因/溯源：fact_relation + derived_metric_operand + metric_trace。

职责：
* metric_trace_plan：只读解析指标/事实/场景，生成关系、operand、trace 差异；
* metric_trace_apply：confirm + plan_id + dry_run=false 的唯一写入口；
* metric_trace_lookup：按指标或事实读取可执行溯源路径。

约束：
* join key 使用 fact_field.code，不写物理表/列；
* derived operand 不得成环；
* trace 的聚合表达式只描述明细侧聚合，物理表仍由 mapping_lookup 解析。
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

OPERAND_ROLES = ("numerator", "denominator", "minuend", "subtrahend",
                 "factor", "other")
RELATION_TYPES = ("metric_to_detail", "detail_to_metric", "rollup_of", "related")


def _s(value: Any) -> str:
    return "" if value is None else str(value)


def _q(value: Any) -> str:
    return ke_db.sql_str(value)


def _json(value: Any, default):
    if isinstance(value, (list, dict)):
        return value
    if not value:
        return default
    try:
        return json.loads(str(value))
    except Exception:  # noqa: BLE001
        return default


def _one(sql: str) -> dict:
    rows = ke_db.psql_csv(sql)
    return dict(rows[0]) if rows else {}


def _rows(sql: str) -> list[dict]:
    return [dict(r) for r in ke_db.psql_csv(sql)]


def _metrics(metric_id: str = "", metric_code: str = "",
             fact_id: str = "") -> list[dict]:
    where = ["status='active'"]
    if fact_id:
        where.append("fact_id=%s" % _q(fact_id))
    if metric_id:
        where.append("metric_id=%s" % _q(metric_id))
    if metric_code:
        where.append("code=%s" % _q(metric_code))
    cond = " AND ".join(where)
    sql = (
        "SELECT 'base_metric' AS metric_kind, metric_id, fact_id, code, name, "
        "       aggregation, measure_expression, measure_field_id, "
        "       filter_expression, ''::text AS expression, "
        "       ''::text AS expression_language, unit, status "
        "  FROM analytics.base_metric WHERE %s "
        "UNION ALL "
        "SELECT 'derived_metric', metric_id, fact_id, code, name, "
        "       ''::text, ''::text, NULL::text, ''::text, expression, "
        "       expression_language, unit, status "
        "  FROM analytics.derived_metric WHERE %s "
        " ORDER BY metric_kind, name, metric_id" % (cond, cond))
    rows = _rows(sql)
    if not rows and metric_code and not metric_id:
        rows = _rows(sql.replace("code=%s" % _q(metric_code),
                                 "name=%s" % _q(metric_code)))
    return rows


def _fact(fact_id: str) -> dict:
    return _one("SELECT * FROM analytics.fact WHERE fact_id=%s" % _q(fact_id))


def _fields(fact_id: str) -> dict[str, dict]:
    rows = _rows(
        "SELECT field_id, code, name, semantic_role, data_type, unit, "
        "       synonyms FROM analytics.fact_field "
        " WHERE fact_id=%s AND status='active' ORDER BY sort_order, field_id"
        % _q(fact_id))
    return {_s(r.get("code")): r for r in rows}


def _existing_relation(from_fact_id: str, to_fact_id: str,
                       relation_id: str = "") -> dict:
    where = ["from_fact_id=%s" % _q(from_fact_id),
             "to_fact_id=%s" % _q(to_fact_id),
             "status='active'"]
    if relation_id:
        where.append("relation_id=%s" % _q(relation_id))
    row = _one("SELECT * FROM analytics.fact_relation WHERE %s LIMIT 1"
               % " AND ".join(where))
    if row:
        row["join_keys"] = _json(row.get("join_keys"), [])
    return row


def _existing_operands(derived_metric_id: str) -> list[dict]:
    return _rows(
        "SELECT ordinal, operand_metric_id, operand_kind, operand_role, "
        "       coefficient, expression_piece "
        "  FROM analytics.derived_metric_operand "
        " WHERE derived_metric_id=%s ORDER BY ordinal" % _q(derived_metric_id))


def _detail_grain_key(fact: dict) -> str:
    parts = [x.strip() for x in re.split(r"[,+]", _s(fact.get("grain")))
             if x.strip()]
    return parts[-1] if parts else ""


def _base_expression(metric: dict, detail_field: str) -> str:
    agg = _s(metric.get("aggregation")).lower()
    measure = _s(metric.get("measure_expression"))
    field = _s(detail_field)
    if agg == "count_distinct":
        expr = "count(distinct %s)" % (field or measure or "*")
    elif agg == "count":
        expr = "count(*)" if (measure in ("", "*") or not field) \
            else "count(%s)" % field
    elif agg in ("sum", "avg", "min", "max"):
        expr = "%s(%s)" % (agg, field or measure)
    else:
        expr = agg or "—"
    filter_expr = _s(metric.get("filter_expression"))
    if filter_expr:
        expr += " FILTER (WHERE %s)" % filter_expr
    return expr


def _answer_for(mapping: Any, metric: dict) -> dict:
    if not isinstance(mapping, dict):
        return {}
    for key in (metric.get("code"), metric.get("name"),
                metric.get("metric_id")):
        value = mapping.get(_s(key))
        if isinstance(value, dict):
            return value
    return {}


def _trace_id(metric_id: str, relation_id: str, detail_field: str,
              expression: str) -> str:
    seed = "|".join((metric_id, relation_id, detail_field, expression))
    return "mt_%s_%s" % (metric_id[:40], hashlib.sha1(
        seed.encode("utf-8")).hexdigest()[:10])


def _path(metric: dict, fact: dict, relation: dict, detail_fact: dict,
          detail_field: dict, operand: dict | None = None) -> list[dict]:
    out = [{"kind": "metric", "id": metric.get("metric_id"),
            "name": metric.get("name")}]
    if operand:
        out.append({"kind": "operand", "id": operand.get("metric_id"),
                    "name": operand.get("name")})
    out += [{"kind": "fact", "id": fact.get("fact_id"),
             "name": fact.get("name")},
            {"kind": "relation", "id": relation.get("relation_id")},
            {"kind": "detail_fact", "id": detail_fact.get("fact_id"),
             "name": detail_fact.get("name")}]
    if detail_field:
        out.append({"kind": "detail_field", "id": detail_field.get("field_id"),
                    "code": detail_field.get("code")})
    return out


def _resolve_metric(value: Any, fact_id: str = "") -> dict:
    text = _s(value).strip()
    if not text:
        return {}
    rows = (_metrics(metric_id=text, fact_id=fact_id)
            or _metrics(metric_code=text, fact_id=fact_id))
    return rows[0] if rows else {}


def _resolve_relation(from_fact_id: str, to_fact_id: str, answers: dict,
                      relation_id: str = "") -> tuple[dict, list[dict]]:
    existing = _existing_relation(from_fact_id, to_fact_id, relation_id)
    raw = (answers or {}).get("relation") or {}
    if not isinstance(raw, dict):
        raw = {}
    join_keys = raw.get("join_keys") or existing.get("join_keys") or []
    relation = {
        "relation_id": _s(raw.get("relation_id") or existing.get("relation_id")
                          or relation_id or
                          "rel_%s_%s" % (from_fact_id, to_fact_id)),
        "from_fact_id": from_fact_id, "to_fact_id": to_fact_id,
        "relation_type": _s(raw.get("relation_type")
                            or existing.get("relation_type")
                            or "metric_to_detail"),
        "cardinality": _s(raw.get("cardinality")
                         or existing.get("cardinality") or "1:N"),
        "join_keys": join_keys if isinstance(join_keys, list) else [],
        "aggregation_note": _s(raw.get("aggregation_note")
                              or existing.get("aggregation_note")),
        "source_scenario_id": _s(raw.get("source_scenario_id")
                                or existing.get("source_scenario_id")),
        "confidence": float(raw.get("confidence")
                            or existing.get("confidence") or 1.0),
        "status": "active",
    }
    return relation, relation["join_keys"]


def _detail_field_for(metric: dict, answer: dict,
                      detail_fields: dict[str, dict], detail_fact: dict) -> str:
    explicit = _s(answer.get("detail_field") or answer.get("field")
                  or answer.get("column"))
    if explicit:
        return explicit
    measure = _s(metric.get("measure_expression"))
    if measure and measure in detail_fields:
        return measure
    agg = _s(metric.get("aggregation")).lower()
    if agg in ("count", "count_distinct"):
        return _detail_grain_key(detail_fact)
    return ""


def _make_trace(root: dict, base: dict, relation: dict, fact: dict,
                detail_fact: dict, metric_fields: dict[str, dict],
                detail_fields: dict[str, dict], answer: dict,
                scenario_id: str, operand: dict | None = None) -> dict:
    detail_code = _detail_field_for(base, answer, detail_fields, detail_fact)
    detail_field = detail_fields.get(detail_code) or {}
    expr = (_s(answer.get("aggregation_expression"))
            or _base_expression(base, detail_code))
    field = metric_fields.get(_s(base.get("measure_expression"))) or {}
    field_id = _s(base.get("measure_field_id") or field.get("field_id"))
    metric_id = _s(root.get("metric_id"))
    metric_kind = _s(root.get("metric_kind"))
    return {
        "trace_id": _trace_id(metric_id, _s(relation.get("relation_id")),
                              detail_code, expr),
        "metric_id": metric_id, "metric_kind": metric_kind,
        "fact_id": _s(fact.get("fact_id")),
        "relation_id": _s(relation.get("relation_id")),
        "detail_fact_id": _s(detail_fact.get("fact_id")),
        "field_id": field_id or None,
        "detail_field_id": detail_field.get("field_id"),
        "operand_metric_id": (_s(operand.get("metric_id"))
                              if operand else None),
        "operand_kind": (_s(operand.get("metric_kind"))
                         if operand else None),
        "aggregation_expression": expr,
        "scenario_id": scenario_id or None,
        "path": _path(root, fact, relation, detail_fact, detail_field, operand),
        "confidence": float(answer.get("confidence") or 1.0),
        "status": "active",
    }



def metric_trace_plan(metric_id: str = "", metric_code: str = "",
                      fact_id: str = "", detail_fact_id: str = "",
                      scenario_ids: Any = None, answers: dict | None = None,
                      relation_id: str = "") -> dict:
    """只读计划：解析指标→事实关系→operand→trace，不写库。"""
    answers = answers if isinstance(answers, dict) else {}
    metrics = _metrics(metric_id=metric_id, metric_code=metric_code,
                       fact_id=fact_id)
    if not metrics:
        return {"ok": False, "error": "metric_not_found",
                "metric_id": metric_id, "metric_code": metric_code,
                "fact_id": fact_id,
                "hint": "先用 fact_match/scenario_lookup 确认 active 指标"}
    metric_fact_id = _s(fact_id or metrics[0].get("fact_id"))
    metrics = [m for m in metrics if _s(m.get("fact_id")) == metric_fact_id]
    if not metrics:
        return {"ok": False, "error": "metric_fact_mismatch",
                "fact_id": metric_fact_id}
    metric_fact = _fact(metric_fact_id)
    detail_fact_id = (_s(detail_fact_id)
                      or _s((answers.get("relation") or {}).get("to_fact_id")))
    if not detail_fact_id:
        return {"ok": False, "error": "detail_fact_required",
                "hint": "传 detail_fact_id，或在 answers.relation.to_fact_id 指定"}
    detail_fact = _fact(detail_fact_id)
    if not metric_fact or not detail_fact:
        return {"ok": False, "error": "fact_not_found",
                "fact_id": metric_fact_id, "detail_fact_id": detail_fact_id}
    if metric_fact_id == detail_fact_id:
        return {"ok": False, "error": "self_relation",
                "hint": "指标事实和明细事实不能相同"}
    metric_fields = _fields(metric_fact_id)
    detail_fields = _fields(detail_fact_id)
    relation, join_keys = _resolve_relation(
        metric_fact_id, detail_fact_id, answers, relation_id)
    scenario_list = scenario_ids or []
    if isinstance(scenario_list, str):
        scenario_list = [x for x in re.split(r"[,\s]+", scenario_list) if x]
    scenario_id = _s(answers.get("scenario_id")
                     or relation.get("source_scenario_id")
                     or (scenario_list[0] if scenario_list else ""))
    if scenario_id and not _s(relation.get("source_scenario_id")):
        relation["source_scenario_id"] = scenario_id

    questions: list[dict] = []
    for key in join_keys:
        if not isinstance(key, dict):
            continue
        left = _s(key.get("from_field"))
        right = _s(key.get("to_field"))
        if left not in metric_fields:
            questions.append({"kind": "join_key_missing", "side": "from_fact",
                              "field": left, "blocking": True})
        if right not in detail_fields:
            questions.append({"kind": "join_key_missing", "side": "detail_fact",
                              "field": right, "blocking": True})
    if not join_keys:
        questions.append({"kind": "join_keys_required", "blocking": True,
                          "hint": "answers.relation.join_keys 不能为空"})

    derived = [m for m in metrics
               if _s(m.get("metric_kind")) == "derived_metric"]
    operand_answers = (answers.get("derived_operands")
                       or answers.get("operands") or [])
    operands: list[dict] = []
    if derived:
        if not isinstance(operand_answers, list) or not operand_answers:
            for dm in derived:
                existing = _existing_operands(_s(dm.get("metric_id")))
                operand_answers.extend(dict(x, metric=dm.get("metric_id"))
                                      for x in existing)
        for raw in operand_answers if isinstance(operand_answers, list) else []:
            dm = next((m for m in derived
                       if _s(m.get("metric_id")) == _s(raw.get("metric"))
                       or _s(m.get("code")) == _s(raw.get("metric"))
                       or _s(m.get("name")) == _s(raw.get("metric"))), {})
            operand = _resolve_metric(raw.get("operand_metric_id")
                                      or raw.get("operand")
                                      or raw.get("operand_name"),
                                      metric_fact_id)
            if not dm or not operand:
                questions.append({"kind": "operand_not_found", "blocking": True,
                                  "metric": raw.get("metric"),
                                  "operand": raw.get("operand")})
                continue
            role = _s(raw.get("operand_role") or raw.get("role") or "other")
            if role not in OPERAND_ROLES:
                role = "other"
            operands.append({
                "derived_metric_id": _s(dm.get("metric_id")),
                "ordinal": int(raw.get("ordinal") or len(operands) + 1),
                "operand_metric_id": _s(operand.get("metric_id")),
                "operand_kind": _s(operand.get("metric_kind")),
                "operand_role": role,
                "coefficient": raw.get("coefficient", 1),
                "expression_piece": _s(raw.get("expression_piece")),
            })
        if not operands:
            questions.append({"kind": "operands_required", "blocking": True,
                              "hint": "派生指标必须提供 answers.derived_operands"})


    trace_answers = answers.get("traces") or {}
    traces: list[dict] = []
    for metric in metrics:
        answer = _answer_for(trace_answers, metric)
        if _s(metric.get("metric_kind")) == "base_metric":
            detail_code = _detail_field_for(metric, answer, detail_fields,
                                            detail_fact)
            if not detail_code and _s(metric.get("aggregation")) != "count":
                questions.append({"kind": "detail_field_required",
                                  "metric": metric.get("code"),
                                  "blocking": True})
                continue
            traces.append(_make_trace(metric, metric, relation, metric_fact,
                                      detail_fact, metric_fields, detail_fields,
                                      answer, scenario_id))
        else:
            root_ops = [o for o in operands
                        if _s(o.get("derived_metric_id")) == _s(metric.get("metric_id"))]
            for op in root_ops:
                base = _resolve_metric(op.get("operand_metric_id"), metric_fact_id)
                if not base:
                    continue
                base_answer = _answer_for(trace_answers, base)
                root_answer = _answer_for(trace_answers, metric)
                if root_answer:
                    base_answer = dict(base_answer, **root_answer)
                traces.append(_make_trace(
                    metric, base, relation, metric_fact, detail_fact,
                    metric_fields, detail_fields, base_answer, scenario_id,
                    operand=base))
    if not traces:
        questions.append({"kind": "traces_required", "blocking": True,
                          "hint": "没有可生成的 metric_trace；检查指标/明细字段"})

    seen, unique_traces = set(), []
    for trace in traces:
        key = (trace.get("metric_id"), trace.get("metric_kind"),
               trace.get("relation_id"), trace.get("detail_field_id"),
               trace.get("aggregation_expression"))
        if key not in seen:
            seen.add(key)
            unique_traces.append(trace)
    traces = unique_traces
    actions = [{"kind": "fact_relation", "id": relation["relation_id"],
                "data": relation}]
    actions += [{"kind": "derived_metric_operand",
                 "id": "%s:%s" % (o["derived_metric_id"], o["ordinal"]),
                 "data": o} for o in operands]
    actions += [{"kind": "metric_trace", "id": t["trace_id"], "data": t}
                for t in traces]
    ready = not any(q.get("blocking") for q in questions)
    payload = {"metric_fact_id": metric_fact_id,
               "detail_fact_id": detail_fact_id,
               "metrics": metrics, "relation": relation,
               "operands": operands, "traces": traces,
               "answers": answers}
    plan_id = hashlib.sha256(json.dumps(
        payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:32]
    return {
        "ok": True, "ready_to_apply": ready, "plan_id": plan_id,
        "metric_fact": metric_fact, "detail_fact": detail_fact,
        "metrics": metrics, "relation": relation, "operands": operands,
        "traces": traces, "actions": actions,
        "questions": questions, "blocking": questions,
        "warnings": [], "hint": (
            "关系/operand/trace 已完整；先 dry_run 展示 diff，再 confirm=true apply。"
            if ready else "先补齐 join_keys / operand / detail_field 后重新 plan。"),
    }


def _nullable(value: Any) -> str:
    text = _s(value)
    return _q(text) if text else "NULL"


def _relation_sql(data: dict) -> str:
    return (
        "INSERT INTO analytics.fact_relation "
        "(relation_id, from_fact_id, to_fact_id, relation_type, cardinality, "
        " join_keys, aggregation_note, source_scenario_id, confidence, status) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'active') "
        "ON CONFLICT (relation_id) DO UPDATE SET from_fact_id=EXCLUDED.from_fact_id, "
        "to_fact_id=EXCLUDED.to_fact_id, relation_type=EXCLUDED.relation_type, "
        "cardinality=EXCLUDED.cardinality, join_keys=EXCLUDED.join_keys, "
        "aggregation_note=EXCLUDED.aggregation_note, "
        "source_scenario_id=EXCLUDED.source_scenario_id, "
        "confidence=EXCLUDED.confidence, status=EXCLUDED.status"
        % (_q(data.get("relation_id")), _q(data.get("from_fact_id")),
           _q(data.get("to_fact_id")), _q(data.get("relation_type")),
           _q(data.get("cardinality")),
           ke_db.sql_json(data.get("join_keys") or []),
           _q(data.get("aggregation_note")),
           _nullable(data.get("source_scenario_id")),
           data.get("confidence") or 0))


def _operand_sql(data: dict) -> str:
    return (
        "INSERT INTO analytics.derived_metric_operand "
        "(derived_metric_id, ordinal, operand_metric_id, operand_kind, "
        " operand_role, coefficient, expression_piece) "
        "VALUES (%s,%d,%s,%s,%s,%s,%s) "
        "ON CONFLICT (derived_metric_id, ordinal) DO UPDATE SET "
        "operand_metric_id=EXCLUDED.operand_metric_id, "
        "operand_kind=EXCLUDED.operand_kind, "
        "operand_role=EXCLUDED.operand_role, "
        "coefficient=EXCLUDED.coefficient, "
        "expression_piece=EXCLUDED.expression_piece"
        % (_q(data.get("derived_metric_id")), int(data.get("ordinal") or 1),
           _q(data.get("operand_metric_id")), _q(data.get("operand_kind")),
           _q(data.get("operand_role")), data.get("coefficient") or 1,
           _q(data.get("expression_piece"))))


def _trace_sql(data: dict) -> str:
    return (
        "INSERT INTO analytics.metric_trace "
        "(trace_id, metric_id, metric_kind, fact_id, relation_id, "
        " detail_fact_id, field_id, detail_field_id, operand_metric_id, "
        " operand_kind, aggregation_expression, scenario_id, path, confidence, status) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'active') "
        "ON CONFLICT (trace_id) DO UPDATE SET metric_id=EXCLUDED.metric_id, "
        "metric_kind=EXCLUDED.metric_kind, fact_id=EXCLUDED.fact_id, "
        "relation_id=EXCLUDED.relation_id, detail_fact_id=EXCLUDED.detail_fact_id, "
        "field_id=EXCLUDED.field_id, detail_field_id=EXCLUDED.detail_field_id, "
        "operand_metric_id=EXCLUDED.operand_metric_id, "
        "operand_kind=EXCLUDED.operand_kind, "
        "aggregation_expression=EXCLUDED.aggregation_expression, "
        "scenario_id=EXCLUDED.scenario_id, path=EXCLUDED.path, "
        "confidence=EXCLUDED.confidence, status=EXCLUDED.status"
        % (_q(data.get("trace_id")), _q(data.get("metric_id")),
           _q(data.get("metric_kind")), _nullable(data.get("fact_id")),
           _nullable(data.get("relation_id")),
           _nullable(data.get("detail_fact_id")),
           _nullable(data.get("field_id")),
           _nullable(data.get("detail_field_id")),
           _nullable(data.get("operand_metric_id")),
           _nullable(data.get("operand_kind")),
           _q(data.get("aggregation_expression")),
           _nullable(data.get("scenario_id")),
           ke_db.sql_json(data.get("path") or []),
           data.get("confidence") or 0))


def metric_trace_lookup(metric_id: str = "", metric_code: str = "",
                        fact_id: str = "") -> dict:
    """读取指标/事实的归因路径；只读。"""
    metrics = _metrics(metric_id=metric_id, metric_code=metric_code,
                       fact_id=fact_id)
    trace_where = ["status='active'"]
    if metric_id:
        trace_where.append("metric_id=%s" % _q(metric_id))
    if fact_id:
        trace_where.append("fact_id=%s" % _q(fact_id))
    if metric_code and not metric_id:
        ids = [_s(m.get("metric_id")) for m in metrics]
        if ids:
            trace_where.append("metric_id IN (%s)"
                               % ",".join(_q(x) for x in ids))
    traces = _rows(
        "SELECT * FROM analytics.v_metric_trace WHERE %s "
        " ORDER BY metric_name, trace_id" % " AND ".join(trace_where))
    for row in traces:
        row["join_keys"] = _json(row.get("join_keys"), [])
        row["path"] = _json(row.get("path"), [])
    relation_ids = {_s(r.get("relation_id")) for r in traces
                    if _s(r.get("relation_id"))}
    relations = []
    if relation_ids:
        relations = _rows(
            "SELECT * FROM analytics.v_fact_relation WHERE relation_id IN (%s)"
            % ",".join(_q(x) for x in relation_ids))
        for row in relations:
            row["join_keys"] = _json(row.get("join_keys"), [])
    derived_ids = {_s(m.get("metric_id")) for m in metrics
                   if _s(m.get("metric_kind")) == "derived_metric"}
    operands = []
    if derived_ids:
        operands = _rows(
            "SELECT * FROM analytics.derived_metric_operand "
            " WHERE derived_metric_id IN (%s) ORDER BY derived_metric_id, ordinal"
            % ",".join(_q(x) for x in derived_ids))
    return {"ok": True, "count": len(traces), "metrics": metrics,
            "traces": traces, "relations": relations, "operands": operands,
            "hint": ("按 relations[].join_keys 下钻到 detail_fact；"
                     "聚合表达式见 traces[].aggregation_expression")}


def metric_trace_apply(kb_id: str, plan_id: str, confirm: bool = False,
                       dry_run: bool = True, metric_id: str = "",
                       metric_code: str = "", fact_id: str = "",
                       detail_fact_id: str = "", scenario_ids: Any = None,
                       answers: dict | None = None,
                       relation_id: str = "") -> dict:
    """唯一写入口：confirm + 匹配 plan_id + dry_run=false。"""
    plan = metric_trace_plan(metric_id, metric_code, fact_id, detail_fact_id,
                             scenario_ids, answers, relation_id)
    if not plan.get("ok"):
        return plan
    if plan_id != plan.get("plan_id"):
        return {"ok": False, "error": "plan_stale",
                "expected_plan_id": plan.get("plan_id"),
                "hint": "配置/answers 已变化；重新 plan 再 apply"}
    if dry_run or not confirm:
        return {"ok": True, "dry_run": True, "applied": False,
                "plan_id": plan.get("plan_id"), "plan": plan}
    if not plan.get("ready_to_apply"):
        return {"ok": False, "error": "needs_confirmation",
                "plan_id": plan.get("plan_id"),
                "questions": plan.get("questions"),
                "hint": "先补齐 blocking 项，不要写库"}
    derived_roots = sorted({_s(o.get("derived_metric_id"))
                            for o in plan.get("operands") or []})
    statements = ["BEGIN;"]
    statements += [_relation_sql(plan["relation"]) + ";"]
    for root in derived_roots:
        statements.append("DELETE FROM analytics.derived_metric_operand "
                          "WHERE derived_metric_id=%s;" % _q(root))
    statements += [_operand_sql(o) + ";" for o in plan.get("operands") or []]
    statements.append(
        "DELETE FROM analytics.metric_trace WHERE fact_id=%s AND relation_id=%s;"
        % (_q(plan["metric_fact"].get("fact_id")),
           _q(plan["relation"].get("relation_id"))))
    statements += [_trace_sql(t) + ";" for t in plan.get("traces") or []]
    statements.append("COMMIT;")
    try:
        ke_db.psql("\n".join(statements))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "write_failed",
                "detail": str(exc)[:800]}
    sync = {}
    if kb_id:
        try:
            sync = ke_analytics.sync_pages_affected(
                kb_id, {"fact": [_s(plan["metric_fact"].get("fact_id")),
                                 _s(plan["detail_fact"].get("fact_id"))]},
                dry_run=False)
        except Exception as exc:  # noqa: BLE001
            sync = {"ok": False, "error": str(exc)[:400]}
    lookup = metric_trace_lookup(metric_id=metric_id,
                                 metric_code=metric_code, fact_id=fact_id)
    return {"ok": True, "applied": True, "plan_id": plan.get("plan_id"),
            "relation": plan.get("relation"),
            "operand_count": len(plan.get("operands") or []),
            "trace_count": len(plan.get("traces") or []),
            "sync": sync, "lookup": lookup}

