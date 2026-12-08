#!/usr/bin/env python3
"""标准取数场景 → 语义层 · 纯函数回归（静态，不连库）。

验证：
1. 6 个标准场景 SQL 都能被受控扫描器解析出表/JOIN/聚合/分组；
2. 表角色按 analytics 事实表/维度表集合判定（维表在前也不会误判事实）；
3. 过滤条件归一（NOT x / 裸布尔列 / x = true）能互相匹配；
4. 指标匹配对 DISTINCT、FILTER 差异有惩罚，不会把不同口径当同一指标；
5. UNION / CTE 等不支持的 SQL 明确返回 unsupported，不猜。
"""
import hashlib
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _helpers as H  # noqa: E402

KE_CORE = os.path.join(H.REPO, "tools", "ke-core")
if KE_CORE not in sys.path:
    sys.path.insert(0, KE_CORE)

import ke_analytics  # noqa: E402
import ke_db  # noqa: E402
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
    # 注意：这是**历史配置回放夹具（legacy config replay）**，只保证旧配置仍能解析；
    # 它不是 SQL 提取能力的证据（空 answers 契约见 _task0010_checks()）。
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
    checks.update(_task0010_checks())
    checks.update(_measure_checks())
    checks.update(_field_scope_checks())
    checks.update(_task0019_checks())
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
        expected = ["scenario_ids", "fact_table", "dimension_tables"]
        if name != "scenario_semantic_validate":
            expected += ["field_scope", "described_tables"]
        checks["%s 参数契约" % name] = all(key in params for key in expected)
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
        for q in facts["suggestions"])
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


# ---------------------------------------------------------------------------
# task_0010 契约：空 answers / 最小补充 / plan_id 与审计 digest / SQL 优先 / 非阻断
# ---------------------------------------------------------------------------
_PROBE_FACT = {
    "fact_id": "fact_e2e_probe", "code": "e2e_probe", "name": "探针事实",
    "grain": "agent_name", "description": "",
    "tables": [{"source_schema": "diag", "source_table": "probe_fact",
                "role": "primary", "grain_keys": ["agent_name"]}],
}


def _probe_catalog(with_fact=True) -> dict:
    catalog = {
        "facts": [], "facts_by_id": {}, "fact_tables": [],
        "fact_table_keys": {("diag", "probe_fact")},
        "dimensions": [], "dimensions_by_id": {}, "dimension_tables": [],
        "dimension_table_keys": set(), "dimension_table_map": {},
        "dimension_binding_ids": set(), "dimension_columns": [],
    }
    if with_fact:
        catalog["facts"] = [dict(_PROBE_FACT)]
        catalog["facts_by_id"] = {_PROBE_FACT["fact_id"]: dict(_PROBE_FACT)}
        catalog["fact_tables"] = [{"fact_id": _PROBE_FACT["fact_id"],
                                   "source_schema": "diag",
                                   "source_table": "probe_fact",
                                   "role": "primary",
                                   "grain_keys": ["agent_name"]}]
    return catalog


def _empty_fact_catalog() -> dict:
    return {"base_metrics": [], "derived_metrics": [], "fact_fields": [],
            "mappings": [], "fact_dimensions": [], "by_semantic": {}}


_STUB_NAMES = ("_load_scenario", "_scenario_facts", "_load_catalog",
               "_load_fact_catalog", "_one", "_rows", "_active_binding",
               "_binding_id_exists", "_write_enabled")


def _stub_semantic_db(scenario, scenario_facts, catalog, fact_catalog,
                      write_enabled=False):
    """把 ke_semantic 的 DB/写开关替换成内存 stub；返回 restore 函数。"""
    originals = {name: getattr(ke_semantic, name) for name in _STUB_NAMES}
    ke_semantic._load_scenario = lambda _sid: scenario
    ke_semantic._scenario_facts = lambda _sid: list(scenario_facts)
    ke_semantic._load_catalog = lambda: catalog
    ke_semantic._load_fact_catalog = lambda _fid: fact_catalog
    ke_semantic._one = lambda *a, **k: {}
    ke_semantic._rows = lambda *a, **k: []
    ke_semantic._active_binding = lambda *a, **k: {
        "binding_id": "bind_e2e_probe", "service_id": "svc_e2e_probe"}
    ke_semantic._binding_id_exists = lambda *a, **k: False
    ke_semantic._write_enabled = lambda: write_enabled

    def restore():
        for name, value in originals.items():
            setattr(ke_semantic, name, value)
    return restore


def _probe_scenario(sql, name="探针场景", semantics=None,
                    sid="e2e_sc_probe", service_name="") -> dict:
    return {"scenario_id": sid, "name": name, "status": "active",
            "service_id": "svc_e2e_probe", "service_status": "active",
            "service_name": service_name, "database_type": "postgresql",
            "source_sql": sql, "sql_semantics": semantics or {}}


def _probe_plan(sql, answers=None, name="探针场景", semantics=None,
                with_fact=True, fact_catalog=None,
                fact_table=None, dimension_tables=None,
                decisions=None, supplements=None,
                field_scope="sql", described_tables=None,
                service_name="") -> dict:
    """不连库跑 _plan_core；场景语义/事实目录全部来自入参。"""
    scenario = _probe_scenario(sql, name, semantics,
                               service_name=service_name)
    restore = _stub_semantic_db(
        scenario, [dict(_PROBE_FACT)] if with_fact else [],
        _probe_catalog(with_fact), fact_catalog or _empty_fact_catalog())
    try:
        return ke_semantic._plan_core(
            scenario_id=scenario["scenario_id"], answers=answers,
            fact_table=fact_table, dimension_tables=dimension_tables,
            decisions=decisions, supplements=supplements,
            field_scope=field_scope, described_tables=described_tables)
    finally:
        restore()


def _probe_apply(sql, answers=None, name="探针场景", semantics=None,
                 with_fact=True, fact_catalog=None, plan_id="",
                 confirm=True, dry_run=True, decisions=None,
                 supplements=None) -> dict:
    scenario = _probe_scenario(sql, name, semantics)
    restore = _stub_semantic_db(
        scenario, [dict(_PROBE_FACT)] if with_fact else [],
        _probe_catalog(with_fact), fact_catalog or _empty_fact_catalog(),
        write_enabled=True)
    try:
        return ke_semantic.scenario_semantic_apply(
            scenario_id=scenario["scenario_id"], kb_id="kb_e2e_probe",
            answers=answers, plan_id=plan_id, confirm=confirm,
            dry_run=dry_run, decisions=decisions, supplements=supplements)
    finally:
        restore()


def _plan_hash(plan: dict) -> str:
    """独立实现有效计划指纹：version/scenario_ids/sql_hashes/fact/plan/actions。"""
    payload = {"version": 1, "scenario_ids": plan["scenario_ids"],
               "sql_hashes": plan["sql"]["hashes"],
               "fact_id": plan["plan"]["fact_id"],
               "plan_fact": plan["plan"], "actions": plan["actions"]}
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True,
                   separators=(",", ":")).encode("utf-8")).hexdigest()[:32]


def _actions(plan: dict, kind: str) -> list:
    return [a["data"] for a in plan.get("actions") or []
            if a.get("kind") == kind]


def _task0010_checks() -> dict:
    checks = {}
    sql_alias = ('-- grain: agent_name\n'
                 'SELECT f.agent_name AS "Agent 名称", '
                 'count(*) AS "调用次数", '
                 'sum(f.result_chars) AS "返回字符数" '
                 'FROM diag.probe_fact f GROUP BY f.agent_name')

    # 0) validate 只做静态检查，必须显式标记未执行 SQL，供任务页强制 run_select
    scenario_v = _probe_scenario(sql_alias)
    restore_v = _stub_semantic_db(
        scenario_v, [dict(_PROBE_FACT)], _probe_catalog(),
        _empty_fact_catalog())
    try:
        validate_v = ke_semantic.scenario_semantic_validate(
            scenario_id=scenario_v["scenario_id"])
    finally:
        restore_v()
    checks["validate 不执行 SQL：标记 requires_run_select"] = (
        validate_v.get("sql_ok") is True
        and validate_v.get("sql_executed") is False
        and validate_v.get("requires_run_select") is True
        and "run_select" in str(validate_v.get("hint") or ""))

    # 1) 空 answers：SQL 中文别名自带语义，第一次 plan 即可 apply
    plan_a = _probe_plan(sql_alias)
    checks["空 answers：中文别名不追问"] = (
        plan_a.get("ready_to_apply") is True
        and plan_a.get("questions") == []
        and plan_a.get("question_counts") == {"blocking": 0, "optional": 0})
    checks["空 answers：动作使用 SQL 别名"] = (
        {m.get("name") for m in _actions(plan_a, "base_metric")}
        == {"调用次数", "返回字符数"}
        and {f.get("name") for f in _actions(plan_a, "fact_field")}
        == {"Agent 名称", "返回字符数"})
    # 有效 answers 会归一成 {labels:{}, fields:{}}，digest 非空；空值本身必须回 ""
    checks["审计 digest：空值返回空、非空稳定"] = (
        ke_semantic._digest({}) == "" and ke_semantic._digest(None) == ""
        and plan_a.get("user_answers_digest") == ""
        and plan_a.get("scenario_semantics_digest") == ""
        and len(plan_a.get("answers_digest") or "") == 32)

    # 2) 缺中文名/枚举：只回非阻断可选问题；bool 不伪造值域
    #    布尔语义来自 FILTER（裸列/WHERE 不会把列标成 boolean）
    sql_bool = ('SELECT f.tool_success, count(*) AS calls, '
                'count(*) FILTER (WHERE f.tool_success) AS success_calls, '
                'sum(f.args_chars) AS args_chars '
                'FROM diag.probe_fact f GROUP BY f.tool_success')
    plan_b0 = _probe_plan(sql_bool)
    optional_b0 = plan_b0.get("suggestions") or []
    blocking_b0 = plan_b0.get("questions") or []
    counts_b0 = plan_b0.get("question_counts") or {}
    checks["缺中文名/枚举只产生可选 suggestions"] = (
        plan_b0.get("ready_to_apply") is True
        and counts_b0.get("blocking") == 0
        and counts_b0.get("optional") == len(optional_b0)
        and {"label", "enum"} <= {q.get("kind") for q in optional_b0}
        and not blocking_b0 and len(optional_b0) >= 2)
    checks["非阻断 hint 区分 blocking/optional"] = (
        "非阻断" in str(plan_b0.get("hint") or "")
        and "apply" in str(plan_b0.get("hint") or ""))
    bool_field_b0 = next(f for f in _actions(plan_b0, "fact_field")
                         if f.get("code") == "tool_success")
    checks["bool 无 answers 不伪造值域/枚举"] = (
        bool_field_b0.get("name") == "tool_success"
        and bool_field_b0.get("value_domain") == ""
        and bool_field_b0.get("is_enum") is True
        and not _actions(plan_b0, "enum_mapping"))

    answers_b1 = {"enums": {"tool_success": {"true": "成功", "false": "失败"}},
                  "labels": {"args_chars": "参数体量"}}
    plan_b1 = _probe_plan(sql_bool, supplements=answers_b1)
    enums_b1 = _actions(plan_b1, "enum_mapping")
    checks["最小 answers 补齐枚举/名称"] = (
        not any(q.get("kind") == "enum" for q in plan_b1.get("suggestions") or [])
        and {e.get("semantic_label") for e in enums_b1} == {"成功", "失败"}
        and {e.get("physical_value") for e in enums_b1} == {"t", "f"}
        and {m.get("name") for m in _actions(plan_b1, "base_metric")}
        >= {"参数体量", "calls"}
        and plan_b1.get("ready_to_apply") is True)
    checks["可选补充减少但仍可 apply"] = (
        (plan_b1.get("question_counts") or {}).get("optional", 0)
        < (plan_b0.get("question_counts") or {}).get("optional", 0)
        and (plan_b1.get("question_counts") or {}).get("blocking") == 0)
    out_replay = _probe_apply(
        sql_bool, supplements=plan_b1.get("plan_supplements"),
        plan_id=plan_b1.get("plan_id") or "")
    checks["plan_answers 可直接复用于 apply"] = (
        out_replay.get("ok") is True and out_replay.get("applied") is False
        and out_replay.get("plan_id") == plan_b1.get("plan_id"))

    # 3) SQL 优先：中文别名/枚举提示/FILTER 归一/派生表达式/聚合
    sql_conflict = ('SELECT count(*) AS "调用次数", '
                    'count(*) FILTER (WHERE NOT f.tool_success) AS "失败次数", '
                    'avg(f.result_chars)::numeric(18,1) AS "平均返回字符数", '
                    'f.tool_success AS "执行结果（true=成功，false=失败）" '
                    'FROM diag.probe_fact f GROUP BY f.tool_success')
    plan_c = _probe_plan(sql_conflict, supplements={
        "labels": {"调用次数": "覆盖名称", "tool_success": "覆盖字段"},
        "enums": {"tool_success": {"true": "OK", "false": "NG"}}})
    metrics_c = {m.get("name"): m for m in _actions(plan_c, "base_metric")}
    field_c = next(f for f in _actions(plan_c, "fact_field")
                   if f.get("code") == "tool_success")
    checks["SQL 中文别名优先于 answers.labels"] = (
        {"调用次数", "失败次数"} <= set(metrics_c)
        and "覆盖名称" not in metrics_c
        and field_c.get("name") == "执行结果")
    checks["SQL 枚举提示优先于 answers.enums"] = (
        {e.get("semantic_label") for e in _actions(plan_c, "enum_mapping")}
        == {"成功", "失败"})
    checks["FILTER 口径 SQL 归一"] = (
        metrics_c["失败次数"].get("filter_expression") == "tool_success=false")
    derived_c = next(m.get("expression")
                     for m in _actions(plan_c, "derived_metric")
                     if m.get("name") == "平均返回字符数")
    checks["派生表达式 SQL 归一"] = derived_c == "avg(result_chars)"

    sql_agg = ('SELECT count(*) FILTER (WHERE NOT f.tool_success) AS failed_calls '
               'FROM diag.probe_fact f')
    plan_c2 = _probe_plan(sql_agg, answers={"metrics": {"failed_calls": {
        "aggregation": "sum", "measure_expression": "args_chars", "unit": "行"}}})
    metric_c2 = _actions(plan_c2, "base_metric")[0]
    checks["聚合/度量表达式 SQL 优先"] = (
        metric_c2.get("aggregation") == "count"
        and metric_c2.get("measure_expression") == "*"
        and metric_c2.get("unit") == "行")

    sql_derived = ('SELECT avg(f.result_chars)::numeric(18,1) AS avg_result_chars '
                   'FROM diag.probe_fact f')
    plan_c3 = _probe_plan(sql_derived, answers={"metrics": {
        "avg_result_chars": {"expression": "sum(result_bytes)"}}})
    checks["派生表达式 SQL 优先于 answers"] = (
        _actions(plan_c3, "derived_metric")[0].get("expression")
        == "avg(result_chars)")

    # 4) plan_id = 有效写计划哈希；answers/digest 只做审计指纹
    checks["plan_id 独立复算一致"] = plan_a.get("plan_id") == _plan_hash(plan_a)
    irrelevant = {"labels": {"not_a_column": "无关名称"},
                  "metrics": {"not_a_metric": {"unit": "x"}}}
    plan_d = _probe_plan(sql_alias, answers=irrelevant)
    checks["不影响动作的 answers 不改变 plan_id"] = (
        plan_d.get("plan_id") == plan_a.get("plan_id")
        and plan_d.get("plan_answers") == irrelevant)
    checks["answers_digest 是独立审计指纹"] = (
        plan_d.get("user_answers_digest")
        and plan_d.get("answers_digest")
        and plan_d.get("user_answers_digest") != plan_a.get("user_answers_digest")
        and plan_d.get("answers_digest") != plan_d.get("plan_id"))
    plan_d2 = _probe_plan(sql_alias, answers=irrelevant)
    checks["answers_digest 可复算稳定"] = (
        plan_d2.get("answers_digest") == plan_d.get("answers_digest")
        and plan_d2.get("user_answers_digest")
        == plan_d.get("user_answers_digest"))
    checks["影响动作的 answers 改变 plan_id"] = (
        plan_b1.get("plan_id") != plan_b0.get("plan_id"))

    semantics = {"answers": {"labels": {"args_chars": "参数体量"}},
                 "field_comments": {"tool_success": "执行结果"}}
    plan_e = _probe_plan(sql_bool, semantics=semantics)
    field_e = next(f for f in _actions(plan_e, "fact_field")
                   if f.get("code") == "tool_success")
    checks["旧场景 sql_semantics.answers 被忽略"] = (
        plan_e.get("legacy_answers_ignored") == ["e2e_sc_probe"]
        and all(m.get("name") != "参数体量"
                for m in _actions(plan_e, "base_metric")))
    checks["场景 field_comments 并入有效 supplements"] = (
        plan_e.get("answers_digest")
        and plan_e.get("user_answers_digest") == ""
        and plan_e.get("scenario_semantics_digest"))
    checks["plan_supplements 只含调用方输入"] = (
        plan_e.get("plan_supplements") == {} and plan_e.get("plan_answers") == {})
    checks["field_comments 持久补字段中文名"] = (
        field_e.get("name") == "执行结果"
        and field_e.get("description") == "执行结果")

    plan_f = _probe_plan(sql_alias, answers={"tables": ["diag.probe_fact"]})
    checks["answers.tables 忽略但仍可 plan"] = (
        "tables" not in (plan_f.get("plan_answers") or {})
        and "tables" in (plan_f.get("ignored_answers") or [])
        and plan_f.get("plan_id") == plan_a.get("plan_id"))
    clean, ignored = ke_semantic._clean_answers(
        {"field_comments": {"agent_name": "Agent 名称"}})
    checks["field_comments 是契约 key"] = (
        "field_comments" in clean and not ignored)

    # 5) apply 边界：缺关键 answers → needs_confirmation；旧 plan_id → plan_stale
    # 真正的“无事实表”才是 blocking；有 FROM 表但事实未登记按场景名/表名 bootstrap。
    sql_no_from = 'SELECT count(*) AS calls'
    plan_g0 = _probe_plan(sql_no_from, name="probe scenario", with_fact=False)
    checks["无事实表 -> 阻断"] = (
        plan_g0.get("ok") is False
        and any(b.get("kind") == "no_fact_table" for b in plan_g0.get("blocking") or []))
    # 单场景同名不同口径 -> blocking question（ok 仍为 true，apply 必须 needs_confirmation）
    sql_metric_conflict = ('SELECT sum(f.result_chars) AS "总量", '
                           'max(f.result_chars) AS "总量" '
                           'FROM diag.probe_fact f')
    plan_g = _probe_plan(sql_metric_conflict)
    checks["指标口径冲突 -> blocking question"] = (
        plan_g.get("ok") is True
        and plan_g.get("ready_to_apply") is False
        and any(q.get("kind") == "metric_conflict" and q.get("blocking")
                for q in plan_g.get("questions") or [])
        and (plan_g.get("question_counts") or {}).get("blocking", 0) >= 1)
    out_g = _probe_apply(sql_metric_conflict,
                         plan_id=plan_g.get("plan_id") or "")
    checks["apply 缺 decisions -> needs_confirmation"] = (
        out_g.get("error") == "needs_confirmation"
        and (out_g.get("question_counts") or {}).get("blocking", 0) >= 1)
    conflict_q = next(q for q in plan_g.get("questions") or []
                      if q.get("kind") == "metric_conflict")
    checks["blocking question 提供稳定 id/options"] = (
        bool(conflict_q.get("id"))
        and [o.get("id") for o in conflict_q.get("options") or []]
        == ["keep_existing", "reject"]
        and conflict_q.get("answer_schema", {}).get("option") == "string")
    plan_keep = _probe_plan(
        sql_metric_conflict,
        decisions={conflict_q["id"]: {"option": "keep_existing"}})
    checks["decision keep_existing 解决 metric conflict"] = (
        plan_keep.get("questions") == []
        and plan_keep.get("ready_to_apply") is True
        and plan_keep.get("decisions_applied")[0].get("question_id")
        == conflict_q["id"])
    plan_reject = _probe_plan(
        sql_metric_conflict,
        decisions={conflict_q["id"]: {"option": "reject"}})
    checks["decision reject 阻断 apply"] = (
        plan_reject.get("ready_to_apply") is False
        and plan_reject.get("rejected_questions")
        and any(b.get("kind") == "question_rejected"
                for b in plan_reject.get("blocking") or []))
    plan_bad = _probe_plan(
        sql_metric_conflict,
        decisions={conflict_q["id"]: {"option": "not_an_option"}})
    checks["非法 decision option 阻断"] = (
        plan_bad.get("ready_to_apply") is False
        and plan_bad.get("decision_errors"))
    out_h = _probe_apply(sql_alias, plan_id="stale_plan_id_0000000000000000")
    checks["apply 旧 plan_id -> plan_stale"] = (
        out_h.get("error") == "plan_stale"
        and out_h.get("expected_plan_id") == plan_a.get("plan_id"))
    out_i = _probe_apply(sql_bool, answers=answers_b1,
                         plan_id=plan_b1.get("plan_id") or "")
    checks["可选问题不阻断 dry_run apply"] = (
        out_i.get("ok") is True and out_i.get("applied") is False
        and out_i.get("dry_run") is True
        and (out_i.get("summary") or {}).get("base_metric", 0) >= 1)
    out_preview = _probe_apply(sql_bool, answers=answers_b1,
                               plan_id=plan_b1.get("plan_id") or "",
                               confirm=False, dry_run=True)
    checks["dry_run 预览不需要 confirm"] = (
        out_preview.get("ok") is True and out_preview.get("dry_run") is True
        and bool(out_preview.get("actions")))
    out_write = _probe_apply(sql_bool, answers=answers_b1,
                             plan_id=plan_b1.get("plan_id") or "",
                             confirm=False, dry_run=False)
    checks["真正写库仍要求 confirm"] = (
        out_write.get("error") == "confirmation_required")

    # 6) 新事实 bootstrap 非阻断；英文场景名/表名也能兜底；value_domain 只来自 answers
    plan_j = _probe_plan(sql_alias, name="刷新探针场景", with_fact=False)
    plan_j_en = _probe_plan(sql_alias, name="probe scenario", with_fact=False)
    checks["新事实 bootstrap 非阻断可 apply"] = (
        plan_j.get("ready_to_apply") is True
        and (plan_j.get("question_counts") or {}).get("blocking") == 0
        and any(q.get("kind") == "fact_bootstrap" and not q.get("blocking")
                for q in plan_j.get("suggestions") or [])
        and bool(_actions(plan_j, "fact_create")))
    checks["英文场景名新事实 bootstrap 不阻断"] = (
        plan_j_en.get("ready_to_apply") is True
        and (plan_j_en.get("question_counts") or {}).get("blocking") == 0
        and any(q.get("kind") == "fact_label" and not q.get("blocking")
                for q in plan_j_en.get("suggestions") or [])
        and bool(_actions(plan_j_en, "fact_create")))
    plan_k = _probe_plan(sql_bool, supplements={"fields": {"tool_success": {
        "value_domain": "成功 / 失败", "is_enum": True}}})
    field_k = next(f for f in _actions(plan_k, "fact_field")
                   if f.get("code") == "tool_success")
    checks["value_domain 只来自 answers"] = (
        field_k.get("value_domain") == "成功 / 失败")
    plan_l = _probe_plan(sql_bool, supplements={
        "enums": {"tool_success": {"true": "成功"}}})
    checks["enum_mapping 只写已给标签"] = (
        [e.get("semantic_label") for e in _actions(plan_l, "enum_mapping")]
        == ["成功"]
        and any(q.get("kind") == "enum" and not q.get("blocking")
                for q in plan_l.get("suggestions") or []))

    # 7) fact_selection：question option -> decision select/create/reject
    fact_a = dict(_PROBE_FACT, fact_id="fact_e2e_a", code="e2e_a", name="事实A")
    fact_b = dict(_PROBE_FACT, fact_id="fact_e2e_b", code="e2e_b", name="事实B")
    ambiguous_catalog = _probe_catalog()
    ambiguous_catalog["facts"] = [fact_a, fact_b]
    ambiguous_catalog["facts_by_id"] = {f["fact_id"]: f for f in (fact_a, fact_b)}
    ambiguous_catalog["fact_tables"] = [
        {"fact_id": f["fact_id"], "source_schema": "diag",
         "source_table": "probe_fact", "role": "primary",
         "grain_keys": ["agent_name"]} for f in (fact_a, fact_b)]
    scenario_amb = _probe_scenario(sql_alias)
    restore_amb = _stub_semantic_db(
        scenario_amb, [], ambiguous_catalog, _empty_fact_catalog())
    try:
        plan_amb = ke_semantic._plan_core(
            scenario_id=scenario_amb["scenario_id"])
    finally:
        restore_amb()
    amb_q = next(q for q in plan_amb.get("questions") or []
                 if q.get("kind") == "fact_selection")
    option_ids = [o.get("id") for o in amb_q.get("options") or []]
    checks["fact_selection question 提供候选选项"] = (
        "select:fact_e2e_a" in option_ids
        and "select:fact_e2e_b" in option_ids
        and "create" in option_ids and "reject" in option_ids)
    restore_amb = _stub_semantic_db(
        scenario_amb, [], ambiguous_catalog, _empty_fact_catalog())
    try:
        plan_amb_select = ke_semantic._plan_core(
            scenario_id=scenario_amb["scenario_id"],
            decisions={amb_q["id"]: {"option": "select:fact_e2e_a"}})
    finally:
        restore_amb()
    checks["fact_selection decision select 生效"] = (
        plan_amb_select.get("target_fact", {}).get("fact_id") == "fact_e2e_a"
        and plan_amb_select.get("target_source") == "decision"
        and plan_amb_select.get("decisions_applied"))

    return checks


def _measure_checks() -> dict:
    """SELECT 公式中的度量列必须在首次提取时标为 measure。"""
    checks = {}
    sql = ('SELECT sum(f.success_count) / NULLIF(sum(f.call_count), 0) '
           'AS "成功率", avg(f.latency_ms) AS "平均耗时" '
           'FROM diag.probe_fact f')
    plan = _probe_plan(sql)
    roles = {f.get("code"): f.get("semantic_role")
             for f in _actions(plan, "fact_field")}
    checks["SELECT 派生公式识别两个度量列"] = (
        roles.get("success_count") == "measure"
        and roles.get("call_count") == "measure")
    checks["SELECT 基础聚合识别度量列"] = (
        roles.get("latency_ms") == "measure")
    count_plan = _probe_plan(
        "SELECT count(f.tool_call_id) AS calls FROM diag.probe_fact f")
    count_roles = {f.get("code") for f in _actions(count_plan, "fact_field")}
    checks["count 行键不误判 measure"] = "tool_call_id" not in count_roles

    described = [{
        "schema": "diag", "table": "probe_fact",
        "columns": [
            {"name": "success_count", "data_type": "numeric",
             "comment": "成功数"},
            {"name": "call_count", "data_type": "numeric",
             "comment": "调用数"},
            {"name": "extra_count", "data_type": "numeric",
             "comment": "额外计数"},
        ],
    }]
    scoped = _probe_plan(
        sql, field_scope="fact_table", described_tables=described,
        service_name="probe_service")
    scoped_roles = {f.get("code"): f.get("semantic_role")
                    for f in _actions(scoped, "fact_field")}
    checks["describe 补充字段继承 SELECT 的 measure 角色"] = (
        scoped_roles.get("success_count") == "measure"
        and scoped_roles.get("call_count") == "measure")
    checks["describe 普通列仍为 descriptive"] = (
        scoped_roles.get("extra_count") == "descriptive")

    existing = {
        "base_metrics": [], "derived_metrics": [],
        "fact_fields": [
            {"field_id": "ff_success", "code": "success_count",
             "name": "成功数", "description": "成功数",
             "data_type": "numeric", "role": "display",
             "semantic_role": "descriptive"},
            {"field_id": "ff_call", "code": "call_count",
             "name": "调用数", "description": "调用数",
             "data_type": "numeric", "role": "display",
             "semantic_role": "descriptive"},
        ],
        "mappings": [
            {"semantic_kind": "non_metric_field", "semantic_id": "ff_success",
             "source_schema": "diag", "source_table": "probe_fact",
             "source_column": "success_count"},
            {"semantic_kind": "non_metric_field", "semantic_id": "ff_call",
             "source_schema": "diag", "source_table": "probe_fact",
             "source_column": "call_count"},
        ],
        "fact_dimensions": [], "by_semantic": {},
    }
    role_plan = _probe_plan(sql, fact_catalog=existing)
    role_q = next((q for q in role_plan.get("questions") or []
                   if q.get("kind") == "fact_field_role"), {})
    checks["已有 descriptive 字段产生角色确认"] = (
        bool(role_q)
        and role_q.get("proposed") == "measure"
        and "apply_role" in [o.get("id") for o in role_q.get("options") or []])
    resolved = _probe_plan(
        sql, fact_catalog=existing,
        decisions={role_q["id"]: {"option": "apply_role"}})
    checks["确认后才把已有字段改为 measure"] = any(
        a.get("kind") == "fact_field"
        and a.get("data", {}).get("semantic_role") == "measure"
        for a in resolved.get("actions") or [])

    # 已有派生指标公式也应参与 measure 判定，即使当前场景 SQL 没有用该字段。
    catalog_derived = {
        "base_metrics": [], "derived_metrics": [{
            "metric_id": "dm_tokens", "code": "avg_tokens",
            "name": "轮次平均 Token", "expression_language": "pseudo",
            "expression": "avg(prompt_tokens + completion_tokens)",
        }],
        "fact_fields": [
            {"field_id": "ff_prompt", "code": "prompt_tokens",
             "name": "输入 Token", "description": "输入 Token",
             "data_type": "numeric", "role": "display",
             "semantic_role": "descriptive"},
            {"field_id": "ff_completion", "code": "completion_tokens",
             "name": "输出 Token", "description": "输出 Token",
             "data_type": "numeric", "role": "display",
             "semantic_role": "descriptive"},
        ],
        "mappings": [
            {"semantic_kind": "non_metric_field", "semantic_id": "ff_prompt",
             "source_schema": "diag", "source_table": "probe_fact",
             "source_column": "prompt_tokens"},
            {"semantic_kind": "non_metric_field", "semantic_id": "ff_completion",
             "source_schema": "diag", "source_table": "probe_fact",
             "source_column": "completion_tokens"},
        ],
        "fact_dimensions": [], "by_semantic": {},
    }
    catalog_plan = _probe_plan(
        "SELECT count(*) AS calls FROM diag.probe_fact", fact_catalog=catalog_derived)
    catalog_cols = {q.get("column") for q in catalog_plan.get("questions") or []
                    if q.get("kind") == "fact_field_role"}
    checks["已有派生指标公式参与 measure 判定"] = (
        {"prompt_tokens", "completion_tokens"} <= catalog_cols)
    return checks


def _field_scope_checks() -> dict:
    """field_scope=fact_table: comment 门禁、差集/变更人工确认。"""
    checks = {}
    sql = ('SELECT f.agent_name AS "Agent 名称", f.no_comment, '
           'count(*) AS "调用次数" FROM diag.probe_fact f '
           'GROUP BY f.agent_name, f.no_comment')
    fact_catalog = {
        "base_metrics": [], "derived_metrics": [],
        "fact_fields": [
            {"field_id": "ff_agent", "code": "agent_name", "name": "Agent 名称",
             "description": "Agent 名称", "data_type": "text", "role": "dimension"},
            {"field_id": "ff_legacy", "code": "legacy_col", "name": "旧字段",
             "description": "旧字段", "data_type": "text", "role": "dimension"},
        ],
        "mappings": [
            {"semantic_kind": "non_metric_field", "semantic_id": "ff_agent",
             "source_schema": "diag", "source_table": "probe_fact",
             "source_column": "agent_name"},
            {"semantic_kind": "non_metric_field", "semantic_id": "ff_legacy",
             "source_schema": "diag", "source_table": "probe_fact",
             "source_column": "legacy_col"},
        ],
        "fact_dimensions": [], "by_semantic": {},
    }
    described = [{
        "schema": "diag", "table": "probe_fact",
        "columns": [
            {"name": "agent_name", "data_type": "text", "comment": "代理名称"},
            {"name": "extra_col", "data_type": "text", "comment": "额外字段说明"},
            {"name": "no_comment", "data_type": "text", "comment": ""},
        ],
    }]
    plan = _probe_plan(sql, fact_catalog=fact_catalog, field_scope="fact_table",
                       described_tables=described, service_name="probe_service")
    extra = [f for f in _actions(plan, "fact_field") if f.get("code") == "extra_col"]
    checks["fact_table 模式只补有 comment 的新字段"] = (
        len(extra) == 1 and extra[0].get("description") == "额外字段说明"
        and not any(f.get("code") == "no_comment" for f in _actions(plan, "fact_field")))
    comment_q = next((q for q in plan.get("questions") or []
                      if q.get("kind") == "field_comment"
                      and q.get("column") == "no_comment"), {})
    checks["无 comment 字段进入非阻断 question"] = (
        bool(comment_q) and comment_q.get("blocking") is False
        and "ignore" in [o.get("id") for o in comment_q.get("options") or []]
        and plan.get("ready_to_apply") is False)  # update/remove still blocking
    checks["comment question 计入 optional"] = (
        (plan.get("question_counts") or {}).get("optional", 0) >= 1
        and any(q.get("id") == comment_q.get("id")
                for q in plan.get("questions") or []))
    update_q = next((q for q in plan.get("questions") or []
                     if q.get("kind") == "fact_field_update"), {})
    remove_q = next((q for q in plan.get("questions") or []
                     if q.get("kind") == "fact_field_remove"), {})
    checks["comment 变化需人工确认"] = (
        update_q.get("proposed") == "代理名称"
        and "apply_description" in [o.get("id") for o in update_q.get("options") or []])
    checks["describe 缺字段需人工确认停用"] = (
        remove_q.get("column") == "legacy_col"
        and "deactivate" in [o.get("id") for o in remove_q.get("options") or []])
    no_describe = _probe_plan(sql, fact_catalog=fact_catalog,
                              field_scope="fact_table")
    checks["未提供 describe 时 fail closed"] = (
        no_describe.get("ready_to_apply") is False
        and any(b.get("kind") == "described_table_required"
                for b in no_describe.get("blocking") or []))
    wrong_service = _probe_plan(
        sql, fact_catalog=fact_catalog, field_scope="fact_table",
        described_tables=[dict(described[0], service={"service_name": "other_mcp"})],
        service_name="probe_service")
    checks["跨服务 describe 结果 fail closed"] = (
        wrong_service.get("ready_to_apply") is False
        and any(b.get("kind") == "described_service_mismatch"
                for b in wrong_service.get("blocking") or []))
    resolved = _probe_plan(
        sql, fact_catalog=fact_catalog, field_scope="fact_table",
        described_tables=described,
        decisions={update_q["id"]: {"option": "apply_description"},
                   remove_q["id"]: {"option": "deactivate"}})
    kinds = [a.get("kind") for a in resolved.get("actions") or []]
    checks["确认后才写 comment/停用动作"] = (
        "fact_field_disable" in kinds and "field_mapping_disable" in kinds
        and any(a.get("kind") == "fact_field"
                and a.get("data", {}).get("field_id") == "ff_agent"
                and a.get("data", {}).get("name") == "代理名称"
                and a.get("data", {}).get("description") == "代理名称"
                for a in resolved.get("actions") or [])
        and not any(q.get("kind") in ("fact_field_update", "fact_field_remove")
                    for q in resolved.get("questions") or []))
    checks["field_comment 非阻断不影响 apply"] = (
        resolved.get("ready_to_apply") is True
        and any(q.get("kind") == "field_comment"
                for q in resolved.get("questions") or []))
    user_plan = _probe_plan(
        sql, fact_catalog=fact_catalog, field_scope="fact_table",
        described_tables=described,
        supplements={"field_comments": {"no_comment": "用户补充字段说明"}})
    no_comment_fields = [f for f in _actions(user_plan, "fact_field")
                         if f.get("code") == "no_comment"]
    checks["用户 field_comment 优先补 SQL 字段"] = (
        len(no_comment_fields) == 1
        and no_comment_fields[0].get("description") == "用户补充字段说明")
    return checks


# ---------------------------------------------------------------------------
# task_0019：source_sql 直接提取 / 显式 semantic_role / aliases·synonyms
# ---------------------------------------------------------------------------
_SOURCE_STUB_NAMES = ("_load_catalog", "_load_fact_catalog", "_one", "_rows",
                      "_service_bindings", "_active_binding",
                      "_binding_id_exists", "_write_enabled", "_source_service",
                      "_load_scenario", "_scenario_facts")


def _stub_source_db(catalog=None, fact_catalog=None, service=True,
                    write_enabled=False):
    """source_sql 模式的内存 stub：不连库、不写 KB、不读场景表。"""
    originals = {name: getattr(ke_semantic, name) for name in _SOURCE_STUB_NAMES}
    ke_semantic._load_catalog = lambda: catalog if catalog is not None \
        else _empty_catalog()
    ke_semantic._load_fact_catalog = lambda _fid: (
        fact_catalog if fact_catalog is not None else _empty_fact_catalog())
    ke_semantic._one = lambda *a, **k: {}
    ke_semantic._rows = lambda *a, **k: []
    ke_semantic._service_bindings = lambda *a, **k: []
    ke_semantic._active_binding = lambda *a, **k: {
        "binding_id": "bind_probe", "binding_type": "self_service"}
    ke_semantic._binding_id_exists = lambda *a, **k: False
    ke_semantic._write_enabled = lambda: write_enabled

    def _no_scenario(*_a, **_k):
        raise AssertionError("source_sql 模式不得读取场景表")

    ke_semantic._load_scenario = _no_scenario
    ke_semantic._scenario_facts = _no_scenario
    if service:
        ke_semantic._source_service = lambda name="": (
            {"service_id": "svc_probe", "service_name": name or "probe_service",
             "database_type": "postgresql", "status": "active"}, [])
    else:
        ke_semantic._source_service = lambda name="": (
            {}, ["service_name_not_provided: 未提供 service_name"])

    def restore():
        for name, value in originals.items():
            setattr(ke_semantic, name, value)
    return restore


def _source_roundtrip(sql, *, supplements=None, decisions=None, fact_id="",
                      fact_table=None, catalog=None, fact_catalog=None,
                      service=True, confirm=True, dry_run=False,
                      field_scope="sql", described_tables=None):
    """source_sql plan → apply 同一 plan_id；返回 (plan, apply, calls)。"""
    calls = {"scripts": [], "affected": [], "scenario_lookup": 0}
    originals = {
        "psql": ke_db.psql,
        "sync": ke_analytics.sync_pages_affected,
        "mapping": ke_analytics.mapping_lookup,
        "scenario": ke_analytics.scenario_lookup,
    }
    ke_db.psql = lambda script, **k: calls["scripts"].append(script)

    def _sync(kb_id, objects, **k):
        calls["affected"].append((kb_id, objects))
        return {"count": 1, "written": 1, "results": []}

    def _lookup(**k):
        calls["scenario_lookup"] += 1
        return {"ok": True, "count": 0}

    ke_analytics.sync_pages_affected = _sync
    ke_analytics.mapping_lookup = lambda *a, **k: {"ok": True}
    ke_analytics.scenario_lookup = _lookup
    restore = _stub_source_db(catalog, fact_catalog, service,
                              write_enabled=True)
    try:
        plan = ke_semantic.scenario_semantic_plan(
            scenario_id="", fact_id=fact_id, supplements=supplements,
            decisions=decisions, fact_table=fact_table,
            field_scope=field_scope, described_tables=described_tables,
            source_sql=sql, service_name="probe_service")
        out = ke_semantic.scenario_semantic_apply(
            scenario_id="", kb_id="kb_probe", fact_id=fact_id,
            supplements=supplements, decisions=decisions, fact_table=fact_table,
            plan_id=plan.get("plan_id") or "", confirm=confirm,
            dry_run=dry_run, field_scope=field_scope,
            described_tables=described_tables,
            source_sql=sql, service_name="probe_service")
        return plan, out, calls
    finally:
        ke_db.psql = originals["psql"]
        ke_analytics.sync_pages_affected = originals["sync"]
        ke_analytics.mapping_lookup = originals["mapping"]
        ke_analytics.scenario_lookup = originals["scenario"]
        restore()


def _synonym_catalog() -> dict:
    """已有 base_metric/derived_metric/fact_field，用于 aliases 写回。"""
    return {
        "base_metrics": [{
            "metric_id": "bm_result_chars", "fact_id": "fact_e2e_probe",
            "code": "result_chars", "name": "返回字符数",
            "description": "返回字符数", "aggregation": "sum",
            "synonyms": ["字符数"], "filter_expression": "",
        }],
        "derived_metrics": [{
            "metric_id": "dm_avg_chars", "fact_id": "fact_e2e_probe",
            "code": "avg_chars", "name": "平均字符数",
            "description": "平均字符数", "expression": "avg(result_chars)",
            "synonyms": [],
        }],
        "fact_fields": [{
            "field_id": "ff_result_chars", "fact_id": "fact_e2e_probe",
            "code": "result_chars", "name": "返回字符数",
            "description": "返回字符数", "data_type": "numeric",
            "role": "display", "semantic_role": "measure", "synonyms": [],
        }, {
            "field_id": "ff_success", "fact_id": "fact_e2e_probe",
            "code": "success_count", "name": "成功数",
            "description": "成功数", "data_type": "numeric",
            "role": "display", "semantic_role": "descriptive", "synonyms": [],
        }],
        "mappings": [
            {"semantic_kind": "non_metric_field", "semantic_id": "ff_result_chars",
             "source_schema": "diag", "source_table": "probe_fact",
             "source_column": "result_chars"},
            {"semantic_kind": "non_metric_field", "semantic_id": "ff_success",
             "source_schema": "diag", "source_table": "probe_fact",
             "source_column": "success_count"},
        ],
        "fact_dimensions": [], "by_semantic": {},
    }


def _task0019_checks() -> dict:
    checks = {}
    import inspect
    for name in ("scenario_semantic_plan", "scenario_semantic_apply"):
        params = inspect.signature(getattr(ke_semantic, name)).parameters
        checks["%s 接收 source_sql/service_name" % name] = (
            {"source_sql", "service_name"} <= set(params))

    # 1) source_sql（无 scenario_id）直接提取：事实/字段/指标/映射动作，无场景动作
    sql = ('SELECT f.agent_name AS "Agent 名称", count(*) AS "调用次数", '
           'sum(f.result_chars) AS "返回字符数" FROM diag.probe_fact f '
           'GROUP BY f.agent_name')
    plan, out, calls = _source_roundtrip(sql)
    kinds = [a.get("kind") for a in plan.get("actions") or []]
    checks["source_sql 无 scenario_id 可 plan"] = (
        plan.get("ok") is True and plan.get("mode") == "source_sql"
        and plan.get("scenario_id") == "" and plan.get("scenario_ids") == []
        and plan.get("ready_to_apply") is True)
    checks["source_sql 生成事实/字段/指标/映射动作"] = {
        "fact_create", "fact_table", "binding", "base_metric", "fact_field",
        "field_mapping"} <= set(kinds)
    checks["source_sql 不生成场景关联动作"] = (
        "scenario_fact" not in kinds
        and all(not a.get("data", {}).get("scenario_id") for a in plan["actions"]))
    checks["source_sql preflight 不伪造场景"] = (
        (plan.get("preflight") or {}).get("mode") == "source_sql"
        and (plan.get("preflight") or {}).get("scenario_exists") is False)
    checks["source_sql 回传 scenario_save 入参但不自动调用"] = (
        (plan.get("scenario_save_args") or {}).get("source_sql") == sql
        and plan["scenario_save_args"].get("service_name") == "probe_service"
        and plan["scenario_save_args"].get("fact_id")
        and not (out.get("scenario_save") or {}))
    checks["source_sql apply 只同步 fact、不查场景页"] = (
        out.get("ok") is True and out.get("applied") is True
        and out.get("mode") == "source_sql"
        and calls["scenario_lookup"] == 0
        and calls["affected"]
        and calls["affected"][0][1].get("scenario") == []
        and "fact" in calls["affected"][0][1]
        and (out.get("validation", {}).get("scenario") or {}).get("skipped") is True)
    checks["source_sql 写库脚本不含 scenario/scenario_fact"] = (
        calls["scripts"] and "INSERT INTO analytics.fact " in calls["scripts"][0]
        and "analytics.scenario" not in calls["scripts"][0])

    # 未提供服务：不伪造 binding/mapping，但事实/字段/指标仍可 apply
    no_service, _out, _calls = _source_roundtrip(
        sql, service=False, dry_run=True)
    no_service_kinds = {a.get("kind") for a in no_service.get("actions") or []}
    checks["source_sql 无服务不阻断但跳过 mapping"] = (
        no_service.get("ok") is True
        and no_service.get("ready_to_apply") is True
        and no_service.get("service", {}).get("resolved") is False
        and not ({"binding", "field_mapping", "enum_mapping"} & no_service_kinds)
        and any(q.get("kind") == "mapping_skipped_no_binding"
                for q in no_service.get("suggestions") or []))

    # service_name → analytics.mcp_service（不要求外部 service_id）
    original_rows = ke_semantic._rows
    try:
        ke_semantic._rows = lambda _sql: [{
            "service_id": "svc_1", "service_name": "probe_service",
            "database_type": "postgresql", "status": "active"}]
        found, found_warnings = ke_semantic._source_service("probe_service")
        ke_semantic._rows = lambda _sql: []
        missing_service, missing_warnings = ke_semantic._source_service(
            "probe_service")
    finally:
        ke_semantic._rows = original_rows
    checks["service_name 唯一匹配 analytics 服务"] = (
        found.get("service_id") == "svc_1" and not found_warnings)
    checks["service_name 查不到只告警不阻断"] = (
        missing_service == {} and missing_warnings
        and missing_warnings[0].startswith("service_not_found"))

    # 2) 显式 semantic_role 高于 SQL 公式推断
    role_sql = 'SELECT sum(f.latency_ms) AS "平均耗时" FROM diag.probe_fact f'
    role_plan, _role_out, _role_calls = _source_roundtrip(
        role_sql, supplements={"fields": {"latency_ms": {
            "semantic_role": "descriptive"}}}, dry_run=True)
    role_fields = {f.get("code"): f.get("semantic_role")
                   for f in _actions(role_plan, "fact_field")}
    checks["新字段显式 descriptive 覆盖 SQL measure 推断"] = (
        role_fields.get("latency_ms") == "descriptive")
    checks["显式角色不产生 fact_field_role 二次确认"] = not any(
        q.get("kind") == "fact_field_role"
        for q in role_plan.get("questions") or [])

    existing = _synonym_catalog()
    explicit_sql = ('SELECT sum(f.success_count) AS "成功数" '
                    'FROM diag.probe_fact f')
    explicit_plan, _eout, _ecalls = _source_roundtrip(
        explicit_sql, catalog=_probe_catalog(), fact_catalog=existing,
        supplements={"fields": {"success_count": {"semantic_role": "measure"}}},
        dry_run=True)
    explicit_actions = [
        a for a in explicit_plan.get("actions") or []
        if a.get("kind") == "fact_field"
        and a.get("data", {}).get("field_id") == "ff_success"]
    checks["已有 descriptive 字段显式 measure 直接生成更新动作"] = (
        len(explicit_actions) == 1
        and explicit_actions[0]["data"].get("semantic_role") == "measure"
        and not any(q.get("kind") == "fact_field_role"
                    for q in explicit_plan.get("questions") or [])
        and explicit_plan.get("explicit_field_roles"))
    same_plan, _sout, _scalls = _source_roundtrip(
        explicit_sql, catalog=_probe_catalog(), fact_catalog=existing,
        supplements={"fields": {"success_count": {
            "semantic_role": "descriptive"}}}, dry_run=True)
    checks["显式 descriptive 压过 SQL 推断且不提问"] = (
        not any(q.get("kind") == "fact_field_role"
                for q in same_plan.get("questions") or [])
        and not any(a.get("kind") == "fact_field"
                    and a.get("data", {}).get("field_id") == "ff_success"
                    and a.get("data", {}).get("semantic_role") == "measure"
                    for a in same_plan.get("actions") or []))

    # 3) aliases/synonyms：扫描已有对象 → synonyms 更新动作 + apply 同步 fact 页
    alias_supp = {"aliases": {
        "result_chars": ["返回字符总量"],
        "avg_chars": "平均字符",
        "success_count": ["执行成功数"],
        "字符数": ["返回长度"],
        "not_an_object": ["不存在"],
    }}
    alias_plan, alias_out, _alias_calls = _source_roundtrip(
        "SELECT count(*) AS calls FROM diag.probe_fact",
        catalog=_probe_catalog(), fact_catalog=existing,
        supplements=alias_supp, dry_run=True)
    by_kind = {}
    for action in alias_plan.get("actions") or []:
        by_kind.setdefault(action.get("kind"), []).append(action.get("data") or {})
    checks["aliases 生成 base_metric synonyms 更新"] = bool(
        by_kind.get("base_metric_synonyms")
        and by_kind["base_metric_synonyms"][0].get("id") == "bm_result_chars"
        and "返回字符总量" in by_kind["base_metric_synonyms"][0].get("synonyms", [])
        and "字符数" in by_kind["base_metric_synonyms"][0].get("synonyms", []))
    checks["aliases 生成 derived_metric synonyms 更新"] = bool(
        by_kind.get("derived_metric_synonyms")
        and by_kind["derived_metric_synonyms"][0].get("id") == "dm_avg_chars"
        and by_kind["derived_metric_synonyms"][0].get("synonyms") == ["平均字符"])
    checks["aliases 生成 fact_field synonyms 更新"] = bool(
        by_kind.get("fact_field_synonyms")
        and by_kind["fact_field_synonyms"][0].get("id") == "ff_success"
        and by_kind["fact_field_synonyms"][0].get("synonyms") == ["执行成功数"])
    checks["aliases 同一对象多 key 合并为一条更新"] = (
        len(by_kind.get("base_metric_synonyms") or []) == 1
        and "返回长度" in by_kind["base_metric_synonyms"][0].get("synonyms", [])
        and "返回字符总量" in by_kind["base_metric_synonyms"][0].get("synonyms", []))
    checks["aliases 汇报 applied/unresolved"] = (
        {item.get("target") for item in alias_plan.get("aliases_applied") or []}
        >= {"result_chars", "avg_chars", "success_count"}
        and [item.get("target")
             for item in alias_plan.get("aliases_unresolved") or []]
        == ["not_an_object"]
        and any(q.get("kind") == "alias_unresolved"
                for q in alias_plan.get("suggestions") or []))
    checks["synonyms 动作 SQL 只更新 synonyms"] = any(
        "UPDATE analytics.base_metric SET synonyms=" in ke_semantic._action_sql(a)
        for a in alias_plan.get("actions") or []
        if a.get("kind") == "base_metric_synonyms")
    checks["synonyms dry_run 计入 summary 与补充报告"] = (
        alias_out.get("summary", {}).get("base_metric_synonyms") == 1
        and alias_out.get("summary", {}).get("fact_field_synonyms") == 1
        and alias_out.get("supplement_report", {}).get("aliases_unresolved"))

    _, alias_write, alias_write_calls = _source_roundtrip(
        "SELECT count(*) AS calls FROM diag.probe_fact",
        catalog=_probe_catalog(), fact_catalog=existing, supplements=alias_supp,
        confirm=True, dry_run=False)
    checks["aliases apply 写 synonyms 并同步 fact 页"] = (
        alias_write.get("ok") is True and alias_write.get("applied") is True
        and any("UPDATE analytics.fact_field SET synonyms=" in script
                for script in alias_write_calls["scripts"])
        and alias_write_calls["affected"]
        and "fact" in alias_write_calls["affected"][0][1]
        and alias_write_calls["affected"][0][1].get("scenario") == [])

    # 4) labels 只接受主名称字符串；未写入必须明示，不能 applied:false 误导
    clean, ignored = ke_semantic._clean_answers({"labels": {
        "ok_name": "有效名称", "dict_name": {"x": "y"}, "list_name": ["a"]}})
    checks["labels 只接受主名称字符串"] = (
        clean.get("labels") == {"ok_name": "有效名称"}
        and "labels.dict_name" in ignored and "labels.list_name" in ignored)
    _clean_bad, bad_ignored = ke_semantic._clean_answers(
        {"labels": ["x"], "aliases": "y"})
    checks["labels/aliases 非对象类型被拒绝并回报"] = (
        "labels" not in _clean_bad and "aliases" not in _clean_bad
        and "labels" in bad_ignored and "aliases" in bad_ignored)

    # 覆盖全部对象：没有写动作时 labels 不能假装已写入
    covered_sql = ('SELECT f.agent_name, count(*) AS "调用次数" '
                   'FROM diag.probe_fact f GROUP BY f.agent_name')
    covered_catalog = dict(existing)
    covered_catalog["base_metrics"] = [{
        "metric_id": "bm_calls", "fact_id": "fact_e2e_probe", "code": "calls",
        "name": "调用次数", "description": "调用次数", "aggregation": "count",
        "synonyms": [], "filter_expression": ""}]
    covered_catalog["fact_fields"] = list(existing["fact_fields"]) + [{
        "field_id": "ff_agent", "fact_id": "fact_e2e_probe",
        "code": "agent_name", "name": "Agent 名称", "description": "Agent 名称",
        "data_type": "text", "role": "display", "semantic_role": "descriptive",
        "synonyms": []}]
    covered_catalog["mappings"] = list(existing["mappings"]) + [{
        "semantic_kind": "non_metric_field", "semantic_id": "ff_agent",
        "source_schema": "diag", "source_table": "probe_fact",
        "source_column": "agent_name"}]
    covered_plan, covered_out, covered_calls = _source_roundtrip(
        covered_sql, catalog=_probe_catalog(), fact_catalog=covered_catalog,
        supplements={"labels": {"调用次数": "新的调用次数"}},
        dry_run=False, confirm=True)
    checks["已有对象 labels 未写入会被明示"] = bool(
        covered_plan.get("labels_unapplied")
        and covered_plan["labels_unapplied"][0].get("reason")
        in ("sql_alias_preferred", "existing_object_unchanged")
        and any(q.get("kind") == "label_ignored"
                for q in covered_plan.get("suggestions") or []))
    checks["无动作时 applied:false 附带 labels 未写入说明"] = (
        covered_out.get("ok") is True and covered_out.get("applied") is False
        and covered_out.get("labels_unapplied")
        and "labels 未写入" in str(covered_out.get("hint") or "")
        and not covered_calls["scripts"] and not covered_calls["affected"])

    # 5) 新对象 aliases 直接进创建动作，不再重复生成 synonyms 更新
    new_alias_plan, _nout, _ncalls = _source_roundtrip(
        'SELECT count(*) AS "调用次数" FROM diag.probe_fact',
        supplements={"aliases": {"调用次数": ["调用总量"]}}, dry_run=True)
    new_metric = next((m for m in _actions(new_alias_plan, "base_metric")
                       if m.get("name") == "调用次数"), {})
    checks["新对象 aliases 合并进 synonyms"] = bool(
        "调用总量" in (new_metric.get("synonyms") or [])
        and not any(a.get("kind") == "base_metric_synonyms"
                    and a.get("data", {}).get("id") == new_metric.get("metric_id")
                    for a in new_alias_plan.get("actions") or []))
    new_field_plan, _nfout, _nfcalls = _source_roundtrip(
        'SELECT f.agent_name AS "Agent 名称", count(*) AS calls '
        'FROM diag.probe_fact f GROUP BY f.agent_name',
        supplements={"aliases": {"Agent 名称": ["Agent 代号"]}}, dry_run=True)
    new_field = next((f for f in _actions(new_field_plan, "fact_field")
                      if f.get("code") == "agent_name"), {})
    checks["新字段 aliases 可按 SQL 别名合并进 synonyms"] = bool(
        "Agent 代号" in (new_field.get("synonyms") or []))
    scenario_alias_plan = _probe_plan(
        "SELECT count(*) AS calls FROM diag.probe_fact",
        fact_catalog=_synonym_catalog(),
        supplements={"aliases": {"result_chars": ["返回总量"]}})
    checks["scenario 模式同样生成 synonyms 更新"] = any(
        a.get("kind") == "base_metric_synonyms"
        and a.get("data", {}).get("id") == "bm_result_chars"
        for a in scenario_alias_plan.get("actions") or [])


    return checks


if __name__ == "__main__":
    sys.exit(main())
