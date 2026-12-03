#!/usr/bin/env python3
"""标准取数场景 → 语义层 · 纯函数回归（静态，不连库）。

验证：
1. 6 个标准场景 SQL 都能被受控扫描器解析出表/JOIN/聚合/分组；
2. 表角色按 analytics 事实表/维度表集合判定（维表在前也不会误判事实）；
3. 过滤条件归一（NOT x / 裸布尔列 / x = true）能互相匹配；
4. 指标匹配对 DISTINCT、FILTER 差异有惩罚，不会把不同口径当同一指标；
5. UNION / CTE 等不支持的 SQL 明确返回 unsupported，不猜。
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _helpers as H  # noqa: E402

KE_CORE = os.path.join(H.REPO, "tools", "ke-core")
if KE_CORE not in sys.path:
    sys.path.insert(0, KE_CORE)

import ke_semantic  # noqa: E402
import ke_semantic_sql  # noqa: E402


def _scenario_sql() -> dict:
    text = H.read(os.path.join(H.REPO, "sql", "analytics", "005_scenario_diag_seed.sql"))
    text += "\n" + H.read(os.path.join(H.REPO, "sql", "analytics", "012_fact_table_join.sql"))
    out = {}
    for match in re.finditer(
            r"\('(sc_[a-z_]+)',\s*'[^']*',\s*'[^']*',\s*'[^']*',\s*'[^']*',"
            r"\s*\$q\$([\s\S]*?)\$q\$", text):
        out[match.group(1)] = match.group(2).strip()
    return out


def main() -> int:
    sqls = _scenario_sql()
    fact_keys = {("diag", "agent_turn_fact"), ("diag", "agent_tool_call_fact")}
    dim_keys = {("diag", "tool_dimension"), ("diag", "tool_dimension_all"),
                ("diag", "tool_problem_dimension"),
                ("diag", "tool_problem_dimension_all")}
    parsed = {sid: ke_semantic_sql.parse_sql(sql) for sid, sql in sqls.items()}
    roles = {sid: {(t["schema"], t["table"]): t["role"]
                   for t in ke_semantic_sql.match_tables(p, fact_keys, dim_keys)["tables"]}
             for sid, p in parsed.items()}

    def agg(sid):
        return [c["aggregation"] for c in parsed[sid]["columns"] if c["aggregation"]]

    checks = {
        "6 个标准场景": set(sqls) == {
            "sc_tool_usage", "sc_tool_unused", "sc_tool_problem_usage",
            "sc_context_tokens", "sc_tool_return_chars", "sc_tool_context"},
        "全部 SQL 可解析": all(p["ok"] for p in parsed.values()),
        "sc_tool_usage 维表在前仍识别": roles.get("sc_tool_usage", {}).get(
            ("diag", "tool_dimension_all")) == "dimension"
            and roles["sc_tool_usage"].get(("diag", "agent_tool_call_fact")) == "fact",
        "sc_tool_problem_usage 2 层维表": roles.get("sc_tool_problem_usage", {}).get(
            ("diag", "tool_problem_dimension_all")) == "dimension",
        "sc_context_tokens 单事实表": roles.get("sc_context_tokens") == {
            ("diag", "agent_turn_fact"): "fact"},
        "sc_tool_context 两事实表 + JOIN": roles.get("sc_tool_context") == {
            ("diag", "agent_tool_call_fact"): "fact",
            ("diag", "agent_turn_fact"): "fact"}
            and len(parsed["sc_tool_context"]["joins"]) == 1,
        "聚合识别": (agg("sc_context_tokens").count("sum") == 4
                     and agg("sc_context_tokens").count("count") == 1
                     and agg("sc_tool_return_chars").count("count") == 3),
        "DISTINCT 识别": any(c["distinct"] for c in
                             parsed["sc_tool_problem_usage"]["columns"]),
        "FILTER 识别": any(c["filter"].replace("f.", "") == "tool_success"
                           for c in parsed["sc_tool_return_chars"]["columns"]),
        "派生列（avg + cast）": any(c["expression_language"] == "derived"
                                    for c in parsed["sc_tool_return_chars"]["columns"]),
        "GROUP BY 序号解析": [g["normalized"] for g in
                              parsed["sc_tool_problem_usage"]["group_by"]]
                            == ["problem_l1_name", "category_l2_name"],
        "过滤条件归一": (
            ke_semantic._norm_filter("f.tool_success") == "tool_success=true"
            and ke_semantic._norm_filter("NOT f.tool_success") == "tool_success=false"
            and ke_semantic._norm_filter("tool_success = true") == "tool_success=true"),
        "UNION 不支持": (lambda p: (not p["ok"])
                         and "unsupported_union" in p["unsupported"])(
            ke_semantic_sql.parse_sql("SELECT a FROM x UNION SELECT a FROM y")),
        "CTE 不支持": (lambda p: (not p["ok"])
                      and "unsupported_cte" in p["unsupported"])(
            ke_semantic_sql.parse_sql("WITH t AS (SELECT 1 AS a) SELECT a FROM t")),
    }

    # 一次性语义：中文列别名 → label；布尔枚举写在别名里 → 不再追问
    alias_parsed = ke_semantic_sql.parse_sql(
        'SELECT f.tool_success AS "执行结果（true=成功，false=失败）", '
        'count(*) AS "调用次数" FROM diag.agent_tool_call_fact f')
    alias_labels = [c["label"] for c in alias_parsed["columns"]]
    checks["中文列别名识别"] = alias_labels == [
        "执行结果（true=成功，false=失败）", "调用次数"]
    enum_label = alias_labels[0]
    checks["枚举提示解析"] = ke_semantic._enum_hint(enum_label) == {
        "true": "成功", "false": "失败"}
    checks["枚举提示剥离"] = ke_semantic._strip_enum_hint(enum_label) == "执行结果"
    checks["纯中文 code 回退"] = ke_semantic._ident("调用次数", "fallback") == "fallback"

    catalog = {
        "fact_table_keys": {("diag", "agent_tool_call_fact")},
        "dimension_table_keys": set(), "dimension_table_map": {},
        "dimensions": [], "dimension_binding_ids": set(),
        "dimension_columns": [], "facts_by_id": {}, "fact_tables": [],
    }
    analysis = ke_semantic._analyze(alias_parsed, catalog)
    checks["指标/字段带中文名称"] = (
        analysis["metrics"][0]["label"] == "调用次数"
        and analysis["metrics"][0]["code"].startswith("bm_")
        and analysis["fields"][0]["label"] == enum_label
        and analysis["fields"][0]["code"] == "tool_success")

    # 口径差异：DISTINCT / FILTER 不能被当作同一指标
    # （名称故意含 calls，聚焦聚合/过滤差异；覆盖护栏另测）
    metric = {"metric_id": "bm_x", "code": "tool_call_count", "name": "calls 工具调用次数",
              "description": "", "aggregation": "count", "filter_expression": ""}
    cand_plain = {"kind": "base_metric", "alias": "calls", "code": "calls",
                  "aggregation": "count", "filter": "",
                  "source": {"schema": "diag", "table": "agent_tool_call_fact",
                             "column": "message_id"}}
    cand_distinct = dict(cand_plain, aggregation="count_distinct")
    cand_filtered = dict(cand_plain, filter="tool_success=true")
    checks["普通 count 命中"] = ke_semantic._score_base_metric(
        cand_plain, metric, []) >= 0.80
    checks["count_distinct 不命中普通 count"] = ke_semantic._score_base_metric(
        cand_distinct, metric, []) < 0.80
    checks["FILTER 口径不命中无过滤指标"] = ke_semantic._score_base_metric(
        cand_filtered, metric, []) < 0.80

    # 覆盖护栏（task_0008）：无物理映射时，同聚合+无过滤不能单独构成覆盖
    chars_metric = {"metric_id": "bm_chars", "code": "result_chars",
                    "name": "工具返回字符数", "description": "",
                    "aggregation": "sum", "filter_expression": ""}

    def _base_cand(label, column, aggregation="sum", filter_value=""):
        return {"kind": "base_metric", "alias": "", "code": "x", "label": label,
                "aggregation": aggregation, "filter": filter_value,
                "source": {"schema": "diag", "table": "agent_tool_call_fact",
                           "column": column}}

    checks["新 sum 指标不被名称相似度误覆盖"] = all(
        ke_semantic._score_base_metric(_base_cand(label, column), chars_metric, [])
        < ke_semantic.COVERAGE_THRESHOLD
        for label, column in (("工具参数字符数", "args_chars"),
                              ("工具返回字节数", "result_bytes"),
                              ("完全无关指标", "other_col")))
    checks["同名同口径仍可覆盖"] = ke_semantic._score_base_metric(
        _base_cand("工具返回字符数", "result_chars"), chars_metric, []) \
        >= ke_semantic.COVERAGE_THRESHOLD
    chars_mapping = {"source_schema": "diag", "source_table": "agent_tool_call_fact",
                     "source_column": "result_chars", "expression": ""}
    checks["映射存在但来源列不同不覆盖"] = ke_semantic._score_base_metric(
        _base_cand("工具返回字符数", "result_bytes"), chars_metric,
        [chars_mapping]) < ke_semantic.COVERAGE_THRESHOLD
    checks["映射同列同聚合覆盖"] = ke_semantic._score_base_metric(
        _base_cand("任意名称", "result_chars"), chars_metric,
        [chars_mapping]) >= ke_semantic.COVERAGE_THRESHOLD
    checks["映射同列不同聚合不覆盖"] = ke_semantic._score_base_metric(
        _base_cand("工具返回字符数", "result_chars", aggregation="avg"),
        chars_metric, [chars_mapping]) < ke_semantic.COVERAGE_THRESHOLD

    # count 的物理来源列不是口径：同表同聚合 + 过滤一致仍可命中
    count_metric = {"metric_id": "bm_success", "code": "success_calls",
                    "name": "工具成功次数", "description": "",
                    "aggregation": "count", "filter_expression": "tool_success = true"}
    count_mapping = {"source_schema": "diag", "source_table": "agent_tool_call_fact",
                     "source_column": "tool_code", "aggregation": "count",
                     "expression": "tool_success = true"}
    count_cand = _base_cand("success_calls", "tool_call_id", aggregation="count",
                            filter_value="tool_success=true")
    checks["count 来源列不同仍按过滤/名称命中"] = \
        ke_semantic._score_base_metric(count_cand, count_metric, [count_mapping]) \
        >= ke_semantic.COVERAGE_THRESHOLD
    checks["count 过滤不同不命中"] = ke_semantic._score_base_metric(
        dict(count_cand, filter=""), count_metric,
        [count_mapping]) < ke_semantic.COVERAGE_THRESHOLD

    # E2E B2 回归：两个新增 sum 指标必须进 missing，不能进 coverage
    b2_sql = ('SELECT sum(f.args_chars) AS "工具参数字符数", '
              'sum(f.result_bytes) AS "工具返回字节数", '
              'sum(f.result_chars) AS "工具返回字符数" '
              'FROM diag.agent_tool_call_fact f')
    b2_catalog = {
        "base_metrics": [dict(chars_metric)], "derived_metrics": [],
        "fact_fields": [], "fact_dimensions": [],
        "by_semantic": {("base_metric", "bm_chars"): [chars_mapping]},
    }
    b2_analysis = ke_semantic._analyze(ke_semantic_sql.parse_sql(b2_sql), catalog)
    b2_matched = ke_semantic._match_existing(b2_analysis, catalog, b2_catalog)
    b2_covered = {str(c.get("code") or "") for c in b2_matched["covered"]["base_metrics"]}
    b2_missing = {str(c.get("label") or "") for c in b2_matched["missing"]["base_metrics"]}
    checks["E2E B2 新 sum 指标进 missing"] = (
        b2_covered == {"result_chars"}
        and b2_missing == {"工具参数字符数", "工具返回字节数"})

    # 派生指标：表达式必须归一相同；表达式不同不能被名称相似度覆盖
    derived_metric = {"metric_id": "dm_x", "code": "avg_result_chars",
                      "name": "工具平均返回字符数", "description": "",
                      "expression": "avg(f.result_chars)"}
    checks["派生指标表达式不同不覆盖"] = ke_semantic._score_derived_metric(
        {"kind": "derived_metric", "label": "工具平均返回字符数", "code": "dm_x",
         "expression": "avg(f.result_bytes)"},
        derived_metric) < ke_semantic.COVERAGE_THRESHOLD
    checks["派生指标表达式归一相同覆盖"] = ke_semantic._score_derived_metric(
        {"kind": "derived_metric", "label": "任意名称", "code": "dm_y",
         "expression": "avg(result_chars)"},
        derived_metric) >= ke_semantic.COVERAGE_THRESHOLD

    # 同 code 不同口径：不能静默覆盖已有指标定义
    overwrite = ke_semantic._existing_code_conflict(
        "base_metric", "result_chars",
        {"aggregation": "sum", "filter": "", "label": "工具返回字节数"},
        b2_catalog,
        {"schema": "diag", "table": "agent_tool_call_fact", "column": "result_bytes"})
    checks["同 code 不同来源列 -> 冲突"] = overwrite.get("blocking") is True
    checks["同 code 同口径不误报"] = not ke_semantic._existing_code_conflict(
        "base_metric", "result_chars", {"aggregation": "sum", "filter": ""},
        b2_catalog,
        {"schema": "diag", "table": "agent_tool_call_fact", "column": "result_chars"})
    checks["派生同 code 不同表达式 -> 冲突"] = ke_semantic._existing_code_conflict(
        "derived_metric", "avg_result_chars", {"label": "工具平均返回字符数"},
        {"derived_metrics": [derived_metric], "by_semantic": {}},
        {}, "avg(result_bytes)").get("blocking") is True
    # 014 三个语义样例：SQL 首行声明粒度；avg(表达式) 为派生指标，不生成新基础指标。
    sample_text = H.read(os.path.join(H.REPO, "sql", "analytics", "014_semantic_test_scenarios.sql"))
    samples = re.findall(r"'-- grain: ([^\n]+)\n(.*?)',\s*'active'", sample_text, re.S)
    sample_parsed = [ke_semantic_sql.parse_sql(sql) for _, sql in samples]
    checks["014 三个样例带 grain 声明"] = [g.strip() for g, _ in samples] == [
        "session_id, message_id",
        "session_id, message_id, tool_call_id",
        "session_id, message_id, agent_id"]
    checks["014 样例均可解析"] = len(sample_parsed) == 3 and all(p["ok"] for p in sample_parsed)
    sample_avg = [c for c in sample_parsed[0]["columns"]
                  if c.get("alias") == "avg_tokens_per_turn"]
    checks["avg(表达式) 归派生"] = bool(sample_avg) and sample_avg[0]["expression_language"] == "derived"
    sample_counts = [c for c in sample_parsed[0]["columns"] if c.get("aggregation") == "count"]
    checks["count 仍是基础指标"] = bool(sample_counts) and sample_counts[0].get("expression_language") in (None, "base")
    checks["粒度关系"] = (
        ke_semantic._grain_relation(["session_id", "message_id"], ["session_id", "message_id"]) == "exact"
        and ke_semantic._grain_relation(["session_id", "message_id"], ["session_id", "message_id", "agent_id"]) == "fact_contains"
        and ke_semantic._grain_relation(["session_id", "message_id", "agent_id"], ["session_id", "message_id"]) == "scenario_contains")

    # 015 两个 golden 场景：sql_semantics.answers 自包含，plan 不依赖调用方补答案。
    golden_text = H.read(os.path.join(H.REPO, "sql", "analytics",
                                      "015_golden_semantic_definitions.sql"))
    payloads = [json.loads(raw) for raw in
                re.findall(r"\$json\$(.*?)\$json\$", golden_text, re.S)]
    checks["015 两个 golden 场景 JSON"] = len(payloads) == 2
    checks["golden JSON 结构"] = all(
        p.get("version") == 1 and (p.get("answers") or {}).get("labels")
        and (p.get("definitions") or {}).get("columns") for p in payloads)
    column_counts = sorted(len((p.get("definitions") or {}).get("columns") or [])
                           for p in payloads)
    checks["golden 定义覆盖全部输出列"] = column_counts == [4, 15]
    checks["golden answers 带单位/字段类型"] = all(
        all("unit" in m for m in (p["answers"].get("metrics") or {}).values())
        and all("data_type" in f for f in (p["answers"].get("fields") or {}).values())
        for p in payloads)
    checks.update(_stage2_checks())
    return H.report(checks, "语义层提取（扫描/匹配）")


def _empty_catalog(**overrides) -> dict:
    catalog = {
        "facts": [], "facts_by_id": {}, "fact_tables": [], "fact_table_keys": set(),
        "dimensions": [], "dimensions_by_id": {}, "dimension_tables": [],
        "dimension_table_keys": set(), "dimension_table_map": {},
        "dimension_binding_ids": set(), "dimension_columns": [],
    }
    catalog.update(overrides)
    return catalog


def _stage2_checks() -> dict:
    checks = {}
    # 0) 工具入口显式接收批量/表角色参数（MCP handler 透传的契约）
    import inspect
    for name in ("scenario_semantic_validate", "scenario_semantic_plan",
                 "scenario_semantic_apply"):
        params = inspect.signature(getattr(ke_semantic, name)).parameters
        checks["%s 参数契约" % name] = all(
            key in params for key in ("scenario_ids", "fact_table", "dimension_tables"))
    # 1) 中文别名 → bm_/dm_ 稳定 code；列顺序变化不影响
    sql_a = ('SELECT f.tool_success AS "执行结果（true=成功，false=失败）", '
             'count(*) AS "调用次数", sum(f.result_chars) AS "返回字符数", '
             'avg(f.result_chars)::numeric(18,1) AS "平均字符数" '
             'FROM diag.unregistered_fact f')
    sql_b = ('SELECT sum(f.result_chars) AS "返回字符数", '
             'count(*) AS "调用次数", '
             'avg(f.result_chars)::numeric(18,1) AS "平均字符数" '
             'FROM diag.unregistered_fact f')
    analysis_a = ke_semantic._analyze(ke_semantic_sql.parse_sql(sql_a),
                                      _empty_catalog())
    analysis_b = ke_semantic._analyze(ke_semantic_sql.parse_sql(sql_b),
                                      _empty_catalog())
    codes_a = {m["label"] or m["alias"]: m["code"] for m in analysis_a["metrics"]}
    codes_b = {m["label"] or m["alias"]: m["code"] for m in analysis_b["metrics"]}
    checks["中文别名 code 稳定且可区分"] = (
        len(set(codes_a.values())) == len(codes_a) == 3
        and all(code.startswith("bm_") for label, code in codes_a.items()
                if label != "平均字符数")
        and codes_a["平均字符数"].startswith("dm_")
        and all(codes_b[label] == code for label, code in codes_a.items()
                if label in codes_b))

    # 2) 表角色：FROM 启发式 / 参数覆盖 / JOIN 未登记只告警
    parsed = ke_semantic_sql.parse_sql(
        "SELECT f.agent_name, count(*) AS total FROM diag.new_fact f "
        "LEFT JOIN diag.new_dim d ON d.agent_name = f.agent_name")
    heuristic = ke_semantic._analyze(parsed, _empty_catalog())
    roles = {tuple(t["table_key"]): (t["role"], t["role_source"])
             for t in heuristic["tables"]}
    checks["FROM 未登记表按事实 + role_source"] = roles.get(
        ("diag", "new_fact")) == ("fact", "from")
    checks["JOIN 未登记表告警不阻断"] = (
        roles.get(("diag", "new_dim"), ("", ""))[0] == "unknown"
        and any(w.get("kind") == "unknown_dimension_join"
                for w in heuristic["warnings"]))
    overridden = ke_semantic._analyze(
        parsed, _empty_catalog(), fact_table="diag.new_fact",
        dimension_tables=["diag.new_dim"])
    roles_overridden = {tuple(t["table_key"]): (t["role"], t["role_source"])
                        for t in overridden["tables"]}
    checks["参数 role 覆盖优先"] = (
        roles_overridden.get(("diag", "new_fact")) == ("fact", "override")
        and roles_overridden.get(("diag", "new_dim")) == ("dimension", "override")
        and not overridden["warnings"])

    # 3) 事实未登记时，指标来源回退到本次分析识别的事实表
    metric_analysis = ke_semantic._analyze(
        ke_semantic_sql.parse_sql('SELECT count(*) AS "调用次数" FROM diag.new_fact f'),
        _empty_catalog(),
        fact_table={"schema": "diag", "table": "new_fact",
                    "role": "primary", "grain_keys": ["k1", "k2"]})
    checks["指标来源回退分析事实表"] = metric_analysis["metrics"][0]["source"] == {
        "schema": "diag", "table": "new_fact", "column": "k2"}

    # 4) 新事实 bootstrap：名称/粒度回退
    boot_analysis = ke_semantic._analyze(
        ke_semantic_sql.parse_sql(
            'SELECT f.agent_name AS "Agent名称", count(*) AS "调用次数" '
            'FROM diag.brand_new_fact f GROUP BY f.agent_name'),
        _empty_catalog(), fact_table="diag.brand_new_fact")
    identity = ke_semantic._fact_identity(
        {"scenario_id": "sc_new", "name": "新场景名称"}, boot_analysis, {},
        "fact_explicit")
    checks["事实名称回退场景名"] = (
        identity["name"] == "新场景名称" and identity["fact_id"] == "fact_explicit")
    checks["事实粒度回退 GROUP BY"] = identity["grain"] == "agent_name"
    checks["事实粒度优先 -- grain 声明"] = ke_semantic._fact_identity(
        {"scenario_id": "sc_new", "name": "新场景名称"},
        dict(boot_analysis, declared_grain=["session_id", "message_id"]), {},
        "fact_explicit")["grain"] == "session_id + message_id"

    # 5) 缺失 binding 改为 action=create，不再阻断 preflight
    original_active_binding = ke_semantic._active_binding
    ke_semantic._active_binding = lambda *a, **k: {}
    try:
        pre_checks, pre_blocking = ke_semantic._preflight(
            {"scenario_id": "sc_ok", "status": "active", "service_id": "svc_x",
             "service_status": "active", "source_sql": "SELECT 1"},
            [{"fact_id": "fact_x"}])
    finally:
        ke_semantic._active_binding = original_active_binding
    checks["preflight 缺 binding 不阻断"] = (
        not pre_blocking
        and pre_checks["binding_actions"][0]["action"] == "create")

    # 6) 新事实动作：无 no_fact_table、自动建 binding、主表 role=primary
    originals = {name: getattr(ke_semantic, name) for name in
                 ("_one", "_rows", "_binding_id_exists")}
    ke_semantic._one = lambda *a, **k: {}
    ke_semantic._rows = lambda *a, **k: []
    ke_semantic._binding_id_exists = lambda *a, **k: False
    try:
        facts = ke_semantic._fact_actions(
            {"scenario_id": "sc_new", "name": "新场景名称", "service_id": "svc_x",
             "database_type": "postgresql"},
            _empty_catalog(), boot_analysis, None, "create", {}, {},
            scenarios=[{"scenario_id": "sc_new", "name": "新场景名称",
                        "service_id": "svc_x", "database_type": "postgresql"}],
            explicit_fact_id="fact_explicit")
    finally:
        for name, value in originals.items():
            setattr(ke_semantic, name, value)
    kinds = [a["kind"] for a in facts["actions"]]
    checks["新建事实不再 no_fact_table"] = not any(
        b.get("kind") == "no_fact_table" for b in facts["blocking"])
    checks["新建事实自动建 binding"] = (
        "binding" in kinds
        and not any(b.get("kind") == "binding_missing" for b in facts["blocking"]))
    checks["主表 role=primary"] = [
        a["data"]["role"] for a in facts["actions"]
        if a["kind"] == "fact_table"] == ["primary"]
    checks["fact_bootstrap 不阻断"] = any(
        q.get("kind") == "fact_bootstrap" and not q.get("blocking")
        for q in facts["questions"])
    # FROM 启发式（不传 fact_table）也必须给新事实主表 primary
    heuristic_boot = ke_semantic._analyze(
        ke_semantic_sql.parse_sql(
            'SELECT f.k AS "键", count(*) AS "次数" FROM diag.heuristic_fact f '
            'GROUP BY f.k'), _empty_catalog())
    originals = {name: getattr(ke_semantic, name) for name in
                 ("_one", "_rows", "_binding_id_exists")}
    ke_semantic._one = lambda *a, **k: {}
    ke_semantic._rows = lambda *a, **k: []
    ke_semantic._binding_id_exists = lambda *a, **k: False
    try:
        heuristic_facts = ke_semantic._fact_actions(
            {"scenario_id": "sc_h", "name": "启发式场景", "service_id": "svc_x",
             "database_type": "postgresql"},
            _empty_catalog(), heuristic_boot, None, "create", {}, {},
            scenarios=[{"scenario_id": "sc_h", "name": "启发式场景",
                        "service_id": "svc_x", "database_type": "postgresql"}],
            explicit_fact_id="fact_heuristic")
    finally:
        for name, value in originals.items():
            setattr(ke_semantic, name, value)
    checks["FROM 启发式新事实主表 primary"] = [
        a["data"]["role"] for a in heuristic_facts["actions"]
        if a["kind"] == "fact_table"] == ["primary"]

    # 7) 批量合并：3 个场景共享事实 → 指标全保留、同口径去重、字段按列去重
    batch_sqls = [
        'SELECT f.agent_name AS "Agent名称", count(*) AS "调用次数" '
        'FROM diag.shared_fact f GROUP BY f.agent_name',
        'SELECT f.model_id AS "模型标识", sum(f.tokens) AS "总Token" '
        'FROM diag.shared_fact f GROUP BY f.model_id',
        'SELECT f.agent_name AS "Agent名称", '
        'avg(f.tokens)::numeric(18,1) AS "平均Token" '
        'FROM diag.shared_fact f GROUP BY f.agent_name',
    ]
    parts = [ke_semantic._analyze(ke_semantic_sql.parse_sql(sql), _empty_catalog(),
                                  fact_table="diag.shared_fact",
                                  scenario_id="sc_%d" % index)
             for index, sql in enumerate(batch_sqls)]
    merged = ke_semantic._merge_analyses(parts)
    checks["批量事实表合并"] = merged["fact_tables"] == [["diag", "shared_fact"]]
    checks["批量指标全部保留"] = len(merged["metrics"]) == 3
    checks["批量字段按列去重"] = [f["column"] for f in merged["fields"]] == [
        "agent_name", "model_id", "tokens"]
    checks["度量字段登记"] = any(
        f.get("semantic_role") == "measure" for f in merged["fields"])
    duplicate = ke_semantic._analyze(
        ke_semantic_sql.parse_sql(batch_sqls[0]), _empty_catalog(),
        fact_table="diag.shared_fact", scenario_id="sc_dup")
    deduped = ke_semantic._merge_analyses([parts[0], duplicate])
    checks["同口径指标去重"] = (
        len(deduped["metrics"]) == 1
        and set(deduped["metrics"][0]["scenario_ids"]) == {"sc_0", "sc_dup"})

    # 8) 同名不同口径 → 冲突问题，不静默覆盖
    left = ke_semantic._analyze(
        ke_semantic_sql.parse_sql('SELECT sum(f.tokens) AS "总量" FROM diag.shared_fact f'),
        _empty_catalog(), fact_table="diag.shared_fact", scenario_id="sc_l")
    right = ke_semantic._analyze(
        ke_semantic_sql.parse_sql('SELECT max(f.tokens) AS "总量" FROM diag.shared_fact f'),
        _empty_catalog(), fact_table="diag.shared_fact", scenario_id="sc_r")
    conflicted = ke_semantic._merge_analyses([left, right])
    conflicts = ke_semantic._metric_conflicts(conflicted["metrics"])
    checks["同名不同口径冲突"] = (
        len(conflicted["metrics"]) == 2 and len(conflicts) == 1
        and conflicts[0].get("blocking") is True)

    # 9) answers 只保留契约 key；by_scenario 局部覆盖
    clean, ignored = ke_semantic._clean_answers({
        "labels": {"a": "甲"}, "enums": {"b": {"true": "是"}},
        "metrics": {}, "fields": {}, "fact": {"name": "事实"},
        "by_scenario": {}, "tables": ["diag.x"]})
    checks["answers 只保留契约 key"] = (
        "tables" not in clean and ignored == ["tables"])
    scoped = ke_semantic._scoped_answers(
        {"labels": {"metric_a": "全局"},
         "by_scenario": {"sc_b": {"labels": {"metric_a": "局部"}}}}, "sc_b")
    checks["by_scenario 局部覆盖"] = (
        scoped["labels"]["metric_a"] == "局部" and "by_scenario" not in scoped)

    # 10) 批量 plan：一次分析/一个 plan_id/全部指标 + 仅同步具体服务
    scenario_map = {}
    for index, sql in enumerate(batch_sqls):
        sid = "sc_%d" % index
        scenario_map[sid] = {
            "scenario_id": sid, "name": "批量场景%d" % index, "status": "active",
            "service_id": "svc_x", "service_status": "active",
            "database_type": "postgresql", "source_sql": sql, "sql_semantics": {}}
    originals = {name: getattr(ke_semantic, name) for name in (
        "_load_scenario", "_scenario_facts", "_load_catalog",
        "_load_fact_catalog", "_one", "_rows", "_active_binding",
        "_binding_id_exists")}
    ke_semantic._load_scenario = lambda sid: scenario_map.get(sid, {})
    ke_semantic._scenario_facts = lambda sid: []
    ke_semantic._load_catalog = lambda: _empty_catalog()
    ke_semantic._load_fact_catalog = lambda fid: {
        "base_metrics": [], "derived_metrics": [], "fact_fields": [],
        "mappings": [], "fact_dimensions": [], "by_semantic": {}}
    ke_semantic._one = lambda *a, **k: {}
    ke_semantic._rows = lambda *a, **k: []
    ke_semantic._active_binding = lambda *a, **k: {}
    ke_semantic._binding_id_exists = lambda *a, **k: False
    try:
        batch_plan = ke_semantic._plan_core(
            scenario_ids=list(scenario_map), fact_table="diag.shared_fact")
        single_plan = ke_semantic._plan_core(
            scenario_id="sc_0", fact_table="diag.shared_fact")
        explicit_plan = ke_semantic._plan_core(
            scenario_id="sc_0", fact_id="fact_missing",
            fact_table="diag.shared_fact")
    finally:
        for name, value in originals.items():
            setattr(ke_semantic, name, value)
    checks["批量 plan 一个 plan_id 全指标"] = (
        bool(batch_plan.get("plan_id"))
        and batch_plan.get("scenario_ids") == list(scenario_map)
        and len(batch_plan["missing"]["base_metrics"]) == 2
        and len(batch_plan["missing"]["derived_metrics"]) == 1
        and batch_plan.get("ready_to_apply") is True)
    checks["批量 plan 场景关联齐全"] = len([
        a for a in batch_plan.get("actions") or []
        if a.get("kind") == "scenario_fact"]) == 3
    checks["批量 plan 只同步具体服务"] = batch_plan.get("services") == ["svc_x"]
    checks["单场景 plan 向后兼容"] = (
        single_plan.get("scenario_id") == "sc_0"
        and single_plan.get("scenario_ids") == ["sc_0"]
        and "fact_bindings" in (single_plan.get("preflight") or {})
        and single_plan.get("plan_id") != batch_plan.get("plan_id"))
    checks["显式 fact_id 缺失 + fact_table 允许新建"] = (
        explicit_plan.get("target_source") == "create"
        and any(a.get("kind") == "fact_create" and a.get("id") == "fact_missing"
                for a in explicit_plan.get("actions") or []))

    # 11) 批量粒度：未声明 `-- grain:` 与单场景同样宽松；显式声明不兼容才阻断
    target_fact = {
        "fact_id": "fact_shared", "code": "shared", "grain": "k1 + k2",
        "tables": [{"source_schema": "diag", "source_table": "shared_fact",
                    "role": "primary", "grain_keys": ["k1", "k2"]}]}
    grain_parts = [
        ke_semantic._analyze(
            ke_semantic_sql.parse_sql(
                'SELECT f.agent_name AS "Agent名称", count(*) AS "调用次数" '
                'FROM diag.shared_fact f GROUP BY f.agent_name'),
            _empty_catalog(fact_table_keys={("diag", "shared_fact")}),
            fact_table="diag.shared_fact", scenario_id="sc_g1"),
        ke_semantic._analyze(
            ke_semantic_sql.parse_sql(
                'SELECT f.model_id AS "模型标识", sum(f.tokens) AS "总Token" '
                'FROM diag.shared_fact f GROUP BY f.model_id'),
            _empty_catalog(fact_table_keys={("diag", "shared_fact")}),
            fact_table="diag.shared_fact", scenario_id="sc_g2"),
    ]
    grain_payload = ke_semantic._batch_grain(
        grain_parts, _empty_catalog(), target_fact, {"fact_fields": [], "mappings": []})
    checks["批量未声明粒度不误判阻断"] = grain_payload["compatible"] is True
    declared_parts = [dict(grain_parts[0], declared_grain=["other_col"])]
    declared_payload = ke_semantic._batch_grain(
        declared_parts, _empty_catalog(), target_fact, {"fact_fields": [], "mappings": []})
    checks["批量声明粒度不兼容仍阻断"] = declared_payload["compatible"] is False

    # 12) count(DISTINCT col) 的物理来源必须是 col，不能回退主表粒度键
    distinct_analysis = ke_semantic._analyze(
        ke_semantic_sql.parse_sql(
            'SELECT count(DISTINCT f.tool_code) AS "使用工具数" '
            'FROM diag.agent_tool_call_fact f'),
        _empty_catalog(fact_table_keys={("diag", "agent_tool_call_fact")}))
    checks["count(DISTINCT) 来源列=参数列"] = (
        distinct_analysis["metrics"][0]["source"]["column"] == "tool_code")
    checks["count(DISTINCT) 默认不可加"] = (
        ke_semantic._default_additivity(
            {"aggregation": "count_distinct"}) == "non_additive")
    count_col_analysis = ke_semantic._analyze(
        ke_semantic_sql.parse_sql(
            'SELECT count(f.tool_code) AS "成功次数" '
            'FROM diag.agent_tool_call_fact f'),
        _empty_catalog(fact_table_keys={("diag", "agent_tool_call_fact")}))
    checks["count(col) 来源列=参数列"] = (
        count_col_analysis["metrics"][0]["source"]["column"] == "tool_code")
    checks["count(*) 度量表达式=*"] = (
        ke_semantic._measure_expression(
            {"aggregation": "count", "arg": "*"},
            {"column": "tool_call_id"}) == "*")
    checks["count(DISTINCT) 度量表达式=参数列"] = (
        ke_semantic._measure_expression(
            {"aggregation": "count_distinct", "arg": "f.tool_code"},
            {"column": "tool_code"}) == "tool_code")
    checks["单位从列/名称推断"] = (
        ke_semantic._infer_unit("duration_ms", "工具平均耗时", "avg") == "ms"
        and ke_semantic._infer_unit("result_chars", "工具返回字符数", "sum") == "字符")
    checks["缺省口径说明非空"] = bool(ke_semantic._default_metric_description(
        {"aggregation": "count"}, "工具调用次数", "count",
        "tool_call_id", "", "tool_call_id"))
    field_comments = ke_semantic._apply_field_comments(
        {"field_comments": {"agent_name": "Agent 名称"}})
    checks["field_comments -> label/description"] = (
        field_comments.get("labels", {}).get("agent_name") == "Agent 名称"
        and field_comments.get("fields", {}).get(
            "agent_name", {}).get("description") == "Agent 名称")

    return checks


if __name__ == "__main__":
    sys.exit(main())
