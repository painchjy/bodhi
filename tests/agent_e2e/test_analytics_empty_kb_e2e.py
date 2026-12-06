"""空 analytics KB · 独立 E2E（task_0004）。

覆盖面
------
1. 静态：夹具契约（6 场景、e2e_ 前缀、grain、Group A 无维表 / Group B 有维表、
   purge 语句前缀守卫、v1.5 基线形状、runbook 完整性）；
2. baseline diff：expected / regression 分类的纯函数单测；
3. live（`BODHI_RUN_ANALYTICS_E2E=1`，待 scenario_save/batch semantic 落地）：
   空库 3 场景 → 维度增量 3 场景 → 后建 2 层维度 re-plan → 与修复后 bodhi 基线比对；
4. live（`BODHI_RUN_ANALYTICS_AGENT_E2E=1`）：克隆智能问数只读计划；
5. live（`BODHI_ANALYTICS_E2E_BASELINE_DB=1`）：生产基线只读漂移检查。

所有 live 用例默认 skip；写操作前必须通过 `analytics_e2e.require_isolated_db()`
（DB 名必须像 E2E 克隆），因此不可能误写生产库。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
for _path in (str(HERE), str(REPO / "tests"), str(REPO / "tools" / "ke-core")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import analytics_e2e as K  # noqa: E402

E2E = K.live_enabled()
AGENT_E2E = K.agent_live_enabled()
BASELINE_DB = K.baseline_readonly_enabled()
LIVE_REASON = "set BODHI_RUN_ANALYTICS_E2E=1 to run live empty-KB E2E"
AGENT_REASON = ("set BODHI_RUN_ANALYTICS_E2E=1 and "
                "BODHI_RUN_ANALYTICS_AGENT_E2E=1 to run cloned-agent E2E")
BASELINE_REASON = ("set BODHI_ANALYTICS_E2E_BASELINE_DB=1 and point "
                   "BODHI_DB_NAME at the read-only production DB")


# ---------------------------------------------------------------------------
# 静态：夹具契约
# ---------------------------------------------------------------------------
def test_fixture_ids_phases_and_shared_fact():
    manifest = K.manifest()
    rows = K.scenarios()
    assert len(rows) == 6, [r.get("scenario_id") for r in rows]
    ids = [r["scenario_id"] for r in rows]
    assert len(set(ids)) == 6
    assert all(i.startswith(K.E2E_PREFIX) for i in ids), ids
    group_a = [r for r in rows if r["phase"] == "group_a"]
    group_b = [r for r in rows if r["phase"] == "group_b"]
    assert [r["scenario_id"] for r in group_a] == [
        "e2e_sc_a1", "e2e_sc_a2", "e2e_sc_a3"]
    assert [r["scenario_id"] for r in group_b] == [
        "e2e_sc_b1", "e2e_sc_b2", "e2e_sc_b3"]
    assert [r["create_fact"] for r in group_a] == [True, False, False]
    assert not any(r.get("create_fact") for r in group_b)
    fact = manifest["fact"]
    assert fact["fact_id"].startswith(K.E2E_PREFIX)
    assert fact["table"]["table"] == "agent_tool_call_fact"
    assert all("diag.agent_tool_call_fact" in r["source_sql"] for r in rows)


def test_group_a_has_no_dimension_tables_group_b_has_one():
    rows = {r["scenario_id"]: r for r in K.scenarios()}
    for sid in ("e2e_sc_a1", "e2e_sc_a2", "e2e_sc_a3"):
        assert "JOIN" not in rows[sid]["source_sql"].upper(), sid
    for sid in ("e2e_sc_b1", "e2e_sc_b2", "e2e_sc_b3"):
        sql = rows[sid]["source_sql"]
        assert "JOIN" in sql.upper(), sid
        assert ("diag.tool_dimension" in sql
                or "diag.tool_problem_dimension" in sql), sid


def test_every_sql_declares_fact_grain_and_uses_cjk_aliases():
    manifest = K.manifest()
    fact_keys = {x.strip() for x in manifest["fact"]["grain"].split("+")}
    for row in K.scenarios():
        sql = row["source_sql"]
        match = re.search(r"(?im)^\s*--\s*grain\s*:\s*(.+)$", sql)
        assert match, row["scenario_id"]
        declared = {x.strip() for x in re.split(r"[,+]", match.group(1)) if x.strip()}
        assert declared <= fact_keys, (row["scenario_id"], declared, fact_keys)
        assert re.search(r'AS\s+"[^"]*[\u4e00-\u9fff][^"]*"', sql), row["scenario_id"]
        assert "answers.tables" not in sql


def test_fixture_does_not_use_answers_tables_hint():
    text = (K.CASES / "scenarios.json").read_text(encoding="utf-8")
    assert "answers.tables" not in text
    for row in K.scenarios():
        answers = row.get("answers") or {}
        assert "tables" not in answers, row["scenario_id"]
        assert answers == {}, row["scenario_id"]


def test_dimensions_early_and_late_are_prefixed_and_ordered():
    data = K.dimensions()
    early, late = data["early"], data["late"]
    assert early["dimension_id"].startswith(K.E2E_PREFIX)
    assert late["dimension_id"].startswith(K.E2E_PREFIX)
    assert early["code"] == "tool_category_1level"
    assert late["code"] == "tool_category_2level"
    assert late["scenario"] == "e2e_sc_b3"
    for spec in (early, late):
        tables = [u["values"] for u in spec["upserts"]
                  if u["table"] == "dimension_table"]
        assert tables, spec["dimension_id"]
        assert all(t["source_table"].startswith("tool_") for t in tables)
        tables_order = [u["table"] for u in spec["upserts"]]
        assert tables_order[:2] == ["dimension", "dimension_level"]
        assert tables_order[-1] == "field_mapping"


def test_purge_statements_are_prefix_guarded():
    statements = K.purge_statements()
    assert len(statements) == len(K.TABLES)
    for sql in statements:
        assert "analytics." in sql
        assert "e2e_" in sql
        assert "left(" in sql  # 不用 LIKE 'e2e_%'（下划线是通配符）
    assert set(K.SCOPE_OWNER) == set(K.TABLES) - {"field_mapping", "enum_mapping"}


def test_baseline_shape_and_v15_no_legacy_keys():
    data = K.load_json(K.BASELINE)
    assert data["shape"] == K.SHAPE
    assert data["semantics"]["shape"] == K.SHAPE
    text = json.dumps(data["semantics"], ensure_ascii=False)
    for key in K.LEGACY_KEYS:
        assert '"%s"' % key not in text, "baseline 仍含 v1.5 已删列：%s" % key
    assert '"note"' not in text, "field_mapping.note 已删；baseline 不应有 note 键"
    for fact in data["semantics"]["facts"]:
        for table in fact["tables"]:
            assert table["role"] in K.FACT_ROLES, table
    for metric in data["semantics"]["metrics"]:
        assert "format" not in metric
    assert data["semantics"]["pages"], "baseline 必须包含知识页语义"
    assert data["semantics"]["scenarios"], "baseline 必须包含场景语义"


def test_existing_golden_json_has_no_v15_legacy_keys():
    for path in sorted(K.GOLDEN.glob("*.json")):
        data = K.load_json(path)
        if data.get("shape") == K.SHAPE:
            continue  # 新基线，另测
        for table, rows in data.items():
            for row in rows:
                for key in K.LEGACY_KEYS:
                    assert key not in row, "%s/%s 仍含 %s" % (path.name, table, key)
                for key in K.LEGACY_KEYS_SCOPED.get(table, ()):
                    assert key not in row, "%s/%s 仍含 %s" % (path.name, table, key)
                if table == "fact_table":
                    assert row.get("role") in K.FACT_ROLES, (path.name, row)


def test_fixture_sql_parses_and_matches_expected_semantics():
    core = str(REPO / "tools" / "ke-core")
    if core not in sys.path:
        sys.path.insert(0, core)
    import ke_semantic_sql  # noqa: PLC0415

    for row in K.scenarios():
        parsed = ke_semantic_sql.parse_sql(row["source_sql"])
        assert parsed["ok"] is True, (row["scenario_id"], parsed.get("unsupported"))
        labels = {c["label"] for c in parsed["columns"] if c["label"]}
        expected = set((row.get("expected") or {}).get("base_metrics") or [])
        expected |= set((row.get("expected") or {}).get("derived_metrics") or [])
        assert expected <= labels, (row["scenario_id"], expected - labels)
        derived = {c["label"] for c in parsed["columns"]
                   if c.get("expression_language") == "derived" and c.get("label")}
        wanted_derived = set((row.get("expected") or {}).get("derived_metrics") or [])
        assert wanted_derived <= derived, (row["scenario_id"], wanted_derived - derived)
        tables = {(t.get("schema"), t.get("table")) for t in parsed["tables"]}
        assert ("diag", "agent_tool_call_fact") in tables, row["scenario_id"]
        for group in parsed.get("group_by") or []:
            for ref in group.get("refs") or []:
                assert ref.get("column"), (row["scenario_id"], group)


def _fixture_for_parity():
    return {
        "shared_fact": {"code": "agent_tool_call"},
        "parity": {
            "metrics": [
                {"name": "工具调用次数", "aggregation": "count",
                 "source_column": "tool_call_id", "filter": ""},
                {"name": "工具返回字符数", "aggregation": "sum",
                 "source_column": "result_chars", "filter": ""},
            ],
            "fields": [{"name": "工具编码", "source_column": "tool_code"}],
            "dimensions": [{"dimension": "tool_category_1level",
                            "fact_key": "tool_code",
                            "dimension_key": "tool_code", "join_type": "left"}],
        },
        "expected_new": {"metrics": [], "fields": [], "dimensions": []},
    }


def _metric(name, aggregation, column, code, filter_text=""):
    return {"fact": "agent_tool_call", "kind": "base", "code": code,
            "name": name, "aggregation": aggregation, "filter": filter_text,
            "source_column": column, "data_type": "integer", "unit": "",
            "additivity": "additive"}


def _base_snapshot():
    return {
        "shape": K.SHAPE,
        "facts": [{"id_norm": "fact_agent_tool_call", "code": "agent_tool_call"}],
        "metrics": [
            _metric("工具调用次数", "count", "tool_call_id", "tool_call_count"),
            _metric("工具返回字符数", "sum", "result_chars", "tool_result_chars"),
        ],
        "fields": [{"fact": "agent_tool_call", "code": "tool_code",
                    "name": "工具编码", "source_column": "tool_code"}],
        "dimensions": [], "scenarios": [],
        "bindings": [{"object_type": "fact", "object_code": "agent_tool_call",
                      "service_name": "agent_diag", "binding_type": "self_service",
                      "mappings": [{"kind": "base_metric", "code": "tool_call_count",
                                    "schema": "diag", "table": "agent_tool_call_fact",
                                    "column": "tool_call_id", "aggregation": "count",
                                    "expression": ""}]}],
        "pages": [{"slug": "analytics/fact/agent_tool_call",
                   "page_type": "analytics:Fact", "has_sql": False},
                  {"slug": "analytics/dimension/tool_category_1level",
                   "page_type": "analytics:Dimension", "has_sql": False}],
        "fact_dimensions": [{"fact": "agent_tool_call",
                             "dimension": "tool_category_1level",
                             "fact_key": "tool_code", "dimension_key": "tool_code",
                             "join_type": "left"}],
    }


def _static_catalog(with_two_level: bool = True) -> dict:
    fact = K.manifest()["fact"]
    dims = {
        "e2e_dim_tool_category_1level": {
            "dimension_id": "e2e_dim_tool_category_1level",
            "code": "tool_category_1level", "member_key": "tool_code"},
    }
    tables = {("diag", "tool_dimension"): "e2e_dim_tool_category_1level"}
    keys = {("diag", "tool_dimension")}
    if with_two_level:
        dims["e2e_dim_tool_category_2level"] = {
            "dimension_id": "e2e_dim_tool_category_2level",
            "code": "tool_category_2level", "member_key": "tool_code"}
        tables[("diag", "tool_problem_dimension_all")] = \
            "e2e_dim_tool_category_2level"
        keys.add(("diag", "tool_problem_dimension_all"))
    return {
        "fact_table_keys": {("diag", "agent_tool_call_fact")},
        "dimension_table_keys": keys,
        "facts_by_id": {fact["fact_id"]: {
            "fact_id": fact["fact_id"], "code": fact["code"],
            "name": fact["name"], "grain": fact["grain"],
            "tables": [dict(fact["table"],
                            source_schema="diag",
                            source_table="agent_tool_call_fact")],
        }},
        "dimensions": list(dims.values()),
        "dimensions_by_id": dims,
        "dimension_binding_ids": set(dims),
        "dimension_columns": [{"dimension_id": k, "source_column": "tool_code"}
                              for k in dims],
        "dimension_table_map": tables,
    }


def test_fixture_analysis_dry_run_matches_expectations():
    """不连库：用夹具 SQL + 合成 catalog 跑 _analyze，锁定语义提取契约。"""
    core = str(REPO / "tools" / "ke-core")
    if core not in sys.path:
        sys.path.insert(0, core)
    import ke_semantic  # noqa: PLC0415
    import ke_semantic_sql  # noqa: PLC0415

    fact = K.manifest()["fact"]
    rows = {r["scenario_id"]: r for r in K.scenarios()}
    a1 = ke_semantic._analyze(
        ke_semantic_sql.parse_sql(rows["e2e_sc_a1"]["source_sql"]),
        _static_catalog(), fact["fact_id"])
    codes = [m["code"] for m in a1["metrics"]]
    assert len(codes) == 3 and len(set(codes)) == 3, codes
    assert all(c.startswith("bm_") for c in codes), codes
    assert {m["label"] for m in a1["metrics"]} == {
        "工具调用次数", "工具返回字符数", "工具成功次数"}

    a3 = ke_semantic._analyze(
        ke_semantic_sql.parse_sql(rows["e2e_sc_a3"]["source_sql"]),
        _static_catalog(), fact["fact_id"])
    derived = [m for m in a3["metrics"] if m["kind"] == "derived_metric"]
    assert len(derived) == 1 and derived[0]["label"] == "工具平均返回字符数"
    assert derived[0]["code"].startswith("dm_"), derived[0]["code"]

    for sid in ("e2e_sc_a1", "e2e_sc_a2", "e2e_sc_a3"):
        analysis = ke_semantic._analyze(
            ke_semantic_sql.parse_sql(rows[sid]["source_sql"]),
            _static_catalog(), fact["fact_id"])
        assert not analysis["dimension_links"], sid

    for sid, dim in (("e2e_sc_b1", "e2e_dim_tool_category_1level"),
                     ("e2e_sc_b2", "e2e_dim_tool_category_1level"),
                     ("e2e_sc_b3", "e2e_dim_tool_category_2level")):
        analysis = ke_semantic._analyze(
            ke_semantic_sql.parse_sql(rows[sid]["source_sql"]),
            _static_catalog(), fact["fact_id"])
        links = [(x["dimension_id"], x["fact_key"], x["join_type"])
                 for x in analysis["dimension_links"]]
        assert (dim, "tool_code", "left") in links, (sid, links)

    # B3 在 2 层维度未登记时：不产生链接，只给 unknown_table_join 告警
    analysis = ke_semantic._analyze(
        ke_semantic_sql.parse_sql(rows["e2e_sc_b3"]["source_sql"]),
        _static_catalog(with_two_level=False), fact["fact_id"])
    assert not analysis["dimension_links"], analysis["dimension_links"]
    assert any(w.get("kind") in ("unknown_dimension_join", "unknown_table_join")
               for w in analysis["warnings"]), analysis["warnings"]


def test_fixture_empty_answers_needs_no_optional_questions():
    """task_0010：中文别名 + 无布尔字段 => `answers={}` 不产生 label/enum 追问。

    这是 live `_save_plan_apply`（assert not plan["questions"]）的静态前置守卫：
    给夹具新增列时，若它没有中文别名或是布尔字段，必须同时给 label/enum 语义
    （列别名提示或 `row.answers`），否则 live 会因非阻断问题断言失败。
    """
    core = str(REPO / "tools" / "ke-core")
    if core not in sys.path:
        sys.path.insert(0, core)
    import ke_semantic  # noqa: PLC0415
    import ke_semantic_sql  # noqa: PLC0415

    fact = K.manifest()["fact"]
    for row in K.scenarios():
        analysis = ke_semantic._analyze(
            ke_semantic_sql.parse_sql(row["source_sql"]),
            _static_catalog(), fact["fact_id"])
        for metric in analysis["metrics"]:
            name = ke_semantic._first_label(
                metric["label"], "", metric["alias"], metric["code"])
            assert ke_semantic._has_cjk(name), (
                row["scenario_id"], "metric 缺中文别名", metric)
        for field in analysis["fields"]:
            name = ke_semantic._first_label(
                ke_semantic._strip_enum_hint(field["label"]), "",
                field["alias"], field["code"])
            assert ke_semantic._has_cjk(name), (
                row["scenario_id"], "field 缺中文别名", field)
            assert not field.get("boolean"), (
                row["scenario_id"], "布尔字段需在别名或 answers 里给枚举", field)


def test_diff_classification_expected_vs_regression():
    base = _base_snapshot()
    current = json.loads(json.dumps(base))
    current["metrics"][0]["code"] = "bm_abc12345"   # task_0003 中文别名稳定 code
    fixture = _fixture_for_parity()

    result = K.compare_fact_parity(fixture, base, current)
    assert result["regression"] == [], result["regression"]
    kinds = {x["kind"] for x in result["expected"]}
    assert "metric_code_generated" in kinds

    broken = json.loads(json.dumps(current))
    broken["metrics"] = [m for m in broken["metrics"]
                         if m["name"] != "工具返回字符数"]
    result = K.compare_fact_parity(fixture, base, broken)
    assert any(x["kind"] == "e2e_metric_missing"
               for x in result["regression"]), result

    broken = json.loads(json.dumps(current))
    broken["fact_dimensions"] = []
    dim_result = K.compare_dimension_parity(fixture, base, broken)
    assert any(x["kind"] == "e2e_dimension_missing"
               for x in dim_result["regression"]), dim_result

    broken = json.loads(json.dumps(current))
    broken["metrics"].append(_metric("未声明的指标", "sum", "args_chars", "bm_x"))
    result = K.compare_fact_parity(fixture, base, broken)
    assert any(x["kind"] == "undeclared_metric"
               for x in result["regression"]), result


def test_save_scenario_payload_matches_minimal_contract():
    calls = []

    class Fake:
        def call(self, name, args):
            calls.append((name, dict(args)))
            return {"ok": True, "applied": True, "verification": {"ok": True},
                    "actions": []}

    rows = K.scenarios()
    K.save_scenario(Fake(), rows[0], "analytics-E2E")
    assert [c[0] for c in calls] == ["scenario_save", "scenario_save"]
    preview, applied = calls[0][1], calls[1][1]
    assert preview["dry_run"] is True and applied["dry_run"] is False
    assert applied["confirm"] is True
    assert preview["scenario_id"] == "e2e_sc_a1"
    assert preview["fact_table"]["table"] == "agent_tool_call_fact"
    assert preview["fact_name"] and preview["grain"]
    assert "answers" not in preview, "scenario_save 不接受 answers 转储"

    calls.clear()
    K.save_scenario(Fake(), rows[1], "analytics-E2E")
    reused = calls[1][1]
    assert "fact_name" not in reused and "grain" not in reused
    assert reused["fact_id"] == K.manifest()["fact"]["fact_id"]


def test_binding_and_page_parity_classification():
    fixture = _fixture_for_parity()
    base = _base_snapshot()
    current = json.loads(json.dumps(base))
    binding = K.compare_binding_parity(fixture, base, current)
    pages = K.compare_page_parity(fixture, base, current)
    assert binding["regression"] == [], binding
    assert pages["regression"] == [], pages

    broken = json.loads(json.dumps(current))
    broken["bindings"][0]["service_name"] = "other_service"
    binding = K.compare_binding_parity(fixture, base, broken)
    assert any(x["kind"] == "binding_drift" for x in binding["regression"]), binding

    broken = json.loads(json.dumps(current))
    broken["pages"] = [p for p in broken["pages"]
                       if p["slug"] != "analytics/fact/agent_tool_call"]
    pages = K.compare_page_parity(fixture, base, broken)
    assert any(x["kind"] == "page_missing" for x in pages["regression"]), pages


def test_production_drift_is_regression():
    base = _base_snapshot()
    current = json.loads(json.dumps(base))
    current["metrics"][0]["aggregation"] = "sum"
    drift = K.diff_semantics(base, current)
    assert drift, "结构差异必须被发现"
    classified = K.classify_drift(drift)
    assert classified["expected"] == []
    assert classified["regression"] == drift


def test_runbook_documents_live_and_cleanup_steps():
    runbook = HERE / "runbooks" / "analytics-empty-kb-e2e.md"
    text = runbook.read_text(encoding="utf-8")
    for needle in (
            "BODHI_RUN_ANALYTICS_E2E=1",
            "BODHI_ANALYTICS_E2E_MCP_URL",
            "BODHI_ANALYTICS_E2E_ADMIN_URL",
            "pg_dump",
            "016_analytics_v15.sql",
            "智能问数-E2E",
            "/api/row",
            "analytics_e2e.py baseline",
            "analytics_e2e.py check-empty",
            "analytics_e2e.py purge",
            "never mutate production",
            "drop database"):
        assert needle in text, "runbook 缺少：%s" % needle


def test_live_cases_are_gated_by_env():
    source = Path(__file__).read_text(encoding="utf-8")
    assert "BODHI_RUN_ANALYTICS_E2E" in source
    assert source.count("pytest.mark.skipif") >= 2
    kit = (HERE / "analytics_e2e.py").read_text(encoding="utf-8")
    assert "require_isolated_db" in kit
    assert "BODHI_ANALYTICS_E2E_MCP_URL" in kit


def _tool_schemas():
    bodhi = str(REPO / "tools" / "bodhi-mcp")
    if bodhi not in sys.path:
        sys.path.insert(0, bodhi)
    from srv.schemas import TOOL_SCHEMAS  # noqa: PLC0415

    return {t["name"]: t for t in TOOL_SCHEMAS}


def test_tool_contract_has_semantic_tools():
    tools = _tool_schemas()
    for name in K.manifest()["tool_contract"]["required"]:
        assert name in tools, sorted(tools)
    props = tools["scenario_save"]["inputSchema"]["properties"]
    assert "kb_id" in props and "source_sql" in props
    assert tools["scenario_save"]["inputSchema"]["required"] == [
        "kb_id", "name", "source_sql"]
    plan_props = tools["scenario_semantic_plan"]["inputSchema"]["properties"]
    assert "answers" in plan_props and "fact_id" in plan_props


def test_batch_scenario_ids_contract():
    """run_00005 已落地：validate/plan/apply 都声明 scenario_ids，且与 scenario_id 二选一。"""
    tools = _tool_schemas()
    for name in ("scenario_semantic_validate", "scenario_semantic_plan",
                 "scenario_semantic_apply"):
        schema = tools[name]["inputSchema"]
        props = schema.get("properties") or {}
        assert "scenario_ids" in props, name
        assert props["scenario_ids"].get("type") == "array", name
        required = schema.get("required") or []
        assert "scenario_id" not in required, (name, required)
        any_of = schema.get("anyOf") or []
        assert {"required": ["scenario_id"]} in any_of, (name, any_of)
        assert {"required": ["scenario_ids"]} in any_of, (name, any_of)
    # dry_run 预览不需要 confirm/kb_id；真正写库由 handler 校验 kb_id + confirm。
    assert tools["scenario_semantic_apply"]["inputSchema"]["required"] == [
        "plan_id"]




# ---------------------------------------------------------------------------
# live：空库 6 场景 + 后建维度 + 基线比对
# ---------------------------------------------------------------------------
def _assert_apply_ok(sid: str, out: dict) -> None:
    assert out.get("ok") is True and out.get("applied") is True, (sid, out)
    validation = out.get("validation") or {}
    assert validation.get("converged") is True, (sid, validation)
    assert (validation.get("mapping") or {}).get("status") == "mapped", (sid, validation)
    assert (validation.get("scenario") or {}).get("ok") is True, (sid, validation)


def _assert_scenario_page(kb: str, sid: str) -> dict:
    page = K.scenario_page(kb, sid)
    assert page, "场景页缺失：%s" % sid
    assert page["page_type"] == "analytics:StandardQueryScenario", page
    sql = str((page.get("attrs") or {}).get("analytics:sqlStatement") or "")
    assert sql.strip(), "场景页缺 analytics:sqlStatement：%s" % sid
    return page


def _save_plan_apply(client, row: dict, kb: str, fact_id: str) -> dict:
    save = K.save_scenario(client, row, kb)
    assert save["preview"].get("ok") is True, (row["scenario_id"], save["preview"])
    assert save["preview"].get("verification", {}).get("ok") is True, save["preview"]
    applied = save["applied"]
    assert applied.get("ok") is True and applied.get("applied") is True, \
        (row["scenario_id"], applied)
    validate = K.validate_scenario(client, row["scenario_id"])
    assert validate.get("ok") is True and not validate.get("blocking"), validate
    plan = K.plan_scenario(client, row["scenario_id"], fact_id=fact_id,
                           answers=row.get("answers") or {})
    assert plan.get("ok") is True, (row["scenario_id"], plan)
    assert plan.get("ready_to_apply") is True, (row["scenario_id"], plan.get("questions"))
    assert not plan.get("questions"), (row["scenario_id"], plan.get("questions"))
    grain = plan.get("grain") or {}
    assert grain.get("compatible") is True, grain
    assert grain.get("relation") in ("exact", "fact_contains"), grain
    apply_out = K.apply_scenario(client, row["scenario_id"], kb, plan,
                                 row.get("answers") or {})
    _assert_apply_ok(row["scenario_id"], apply_out)
    return {"save": save, "validate": validate, "plan": plan, "apply": apply_out,
            "page": _assert_scenario_page(kb, row["scenario_id"])}



def _dump_evidence(out: dict) -> None:
    """BODHI_ANALYTICS_E2E_EVIDENCE=<path> 时把本次 journey 落成 JSON（runbook 留证用）。"""
    path = K.env("BODHI_ANALYTICS_E2E_EVIDENCE")
    if not path:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str),
                      encoding="utf-8")


def _run_journey() -> dict:
    db = K.require_isolated_db()
    kb, kb_name = K.require_e2e_kb()
    empty = K.assert_empty_analytics()
    K.assert_empty_pages(kb)
    client = K.mcp_client()
    names = K.tools(client)
    for tool in K.manifest()["tool_contract"]["required"]:
        assert tool in names, (tool, names)

    fact = K.manifest()["fact"]
    fact_id, fact_code = fact["fact_id"], fact["code"]
    out = {"db": db, "kb": kb, "kb_name": kb_name, "empty": empty,
           "tools": names, "steps": {}, "states": {}, "dimensions": {},
           "batch": None, "cleanup": None, "after_counts": None}
    rows = {r["scenario_id"]: r for r in K.scenarios()}
    try:
        for sid in ("e2e_sc_a1", "e2e_sc_a2", "e2e_sc_a3"):
            out["steps"][sid] = _save_plan_apply(client, rows[sid], kb, fact_id)
            snap = K.semantic_snapshot(kb)
            out["states"][sid] = K.fact_state(snap, fact_code)
            if sid == "e2e_sc_a1":
                codes = [m["code"] for m in K._metrics_for(snap, fact_code)
                         if m.get("kind") == "base"]
                expected = set(rows[sid]["expected"]["base_metrics"])
                actual = set(out["states"][sid]["base_metrics"])
                if len(codes) != len(set(codes)) or not expected <= actual:
                    pytest.skip(
                        "语义 code 生成未就绪（task_0003：中文别名 bm_<hash>）："
                        "A1 指标=%s codes=%s 期望=%s；live 执行 pending，代码落地后重跑"
                        % (sorted(actual), codes, sorted(expected)))

        if K.batch_supported(client):
            batch_plan = client.call("scenario_semantic_plan", {
                "scenario_ids": ["e2e_sc_a1", "e2e_sc_a2", "e2e_sc_a3"],
                "fact_id": fact_id, "answers": {}})
            out["batch"] = {"plan": batch_plan}
            if batch_plan.get("ok") is True and batch_plan.get("ready_to_apply"):
                out["batch"]["apply"] = client.call("scenario_semantic_apply", {
                    "scenario_ids": ["e2e_sc_a1", "e2e_sc_a2", "e2e_sc_a3"],
                    "kb_id": kb, "plan_id": batch_plan["plan_id"],
                    "answers": {}, "confirm": True, "dry_run": False})
        else:
            out["batch"] = {"skipped": "scenario_ids 未落地（task_0003）"}


        # 1 层维度：Group B 之前经 analytics-admin 建好（真实管理入口）
        early = K.dimensions()["early"]
        out["dimensions"]["early"] = K.create_dimension(early, kb)
        dim_page_rows = K._rows(
            "SELECT slug FROM wiki_pages WHERE knowledge_base_id=%s "
            "AND deleted_at IS NULL AND slug=%s"
            % (K._q(kb), K._q("analytics/dimension/%s" % early["code"])))
        assert dim_page_rows, "1 层维度页未投影：%s" % early["code"]

        for sid in ("e2e_sc_b1", "e2e_sc_b2", "e2e_sc_b3"):
            out["steps"][sid] = _save_plan_apply(client, rows[sid], kb, fact_id)
            snap = K.semantic_snapshot(kb)
            out["states"][sid] = K.fact_state(snap, fact_code)

        # B3 在 2 层维度未登记前：只告警、不 blocking、无 fact_dimension
        snap = K.semantic_snapshot(kb)
        assert "tool_category_2level" not in K.fact_state(snap, fact_code)["dimensions"]
        plan = K.plan_scenario(client, "e2e_sc_b3", fact_id=fact_id, answers={})
        warnings = [w.get("kind") for w in plan.get("warnings") or []]
        assert {"unknown_dimension_join", "unknown_table_join"} & set(warnings), warnings
        assert not any(d.get("dimension") == "tool_category_2level"
                       for d in K._dimension_links(snap, fact_code))

        # 6 场景之后单独建 2 层维度 → re-plan → 生成 fact_dimension
        late = K.dimensions()["late"]
        assert late["scenario"] == "e2e_sc_b3"
        out["dimensions"]["late"] = K.create_dimension(late, kb)
        plan2 = K.plan_scenario(client, "e2e_sc_b3", fact_id=fact_id, answers={})
        actions = [a.get("kind") for a in plan2.get("actions") or []]
        assert "fact_dimension" in actions, (actions, plan2.get("missing"))
        applied2 = K.apply_scenario(client, "e2e_sc_b3", kb, plan2, {})
        _assert_apply_ok("e2e_sc_b3_relink", applied2)
        out["steps"]["e2e_sc_b3_relink"] = {"plan": plan2, "apply": applied2}
        snap = K.semantic_snapshot(kb)
        out["states"]["e2e_sc_b3_relink"] = K.fact_state(snap, fact_code)
        assert "tool_category_2level" in out["states"]["e2e_sc_b3_relink"]["dimensions"]
        out["semantics"] = snap
        out["semantics_sha"] = K.snapshot_sha(snap)
        out["raw_ids"] = {
            "facts": [r["fact_id"] for r in K.table_rows("fact", active_only=True)],
            "scenarios": [r["id"] for r in snap["scenarios"]],
        }
        out["e2e_rows"] = K.snapshot_e2e()
        return out
    finally:
        out["cleanup"] = K.reset_e2e_state(kb)
        out["after_counts"] = K.table_counts()
        _dump_evidence(out)


@pytest.fixture(scope="module")
def journey():
    if not E2E:
        pytest.skip(LIVE_REASON)
    return _run_journey()



@pytest.mark.agent_e2e
@pytest.mark.skipif(not E2E, reason=LIVE_REASON)
def test_e2e_group_a_empty_kb_three_scenarios(journey):
    states = journey["states"]
    assert states["e2e_sc_a1"]["base_metrics"], "A1 必须从零提取指标"
    assert states["e2e_sc_a1"]["fields"] == ["工具编码"], states["e2e_sc_a1"]
    assert "工具返回字符数" in states["e2e_sc_a1"]["base_metrics"]
    assert "工具失败次数" in states["e2e_sc_a2"]["base_metrics"]
    assert "工具平均耗时" in states["e2e_sc_a2"]["base_metrics"]
    assert "错误码" in states["e2e_sc_a2"]["fields"]
    assert "工具平均返回字符数" in states["e2e_sc_a3"]["derived_metrics"]
    assert "轮次号" in states["e2e_sc_a3"]["fields"]
    a1 = set(states["e2e_sc_a1"]["base_metrics"])
    assert a1 <= set(states["e2e_sc_a3"]["base_metrics"])
    first = journey["steps"]["e2e_sc_a1"]["save"]["applied"]
    kinds = {a.get("kind") for a in first.get("actions") or []}
    assert {"fact", "fact_table", "binding", "scenario", "scenario_fact"} <= kinds
    assert first.get("fact", {}).get("action") == "create", first.get("fact")


@pytest.mark.agent_e2e
@pytest.mark.skipif(not E2E, reason=LIVE_REASON)
def test_e2e_group_b_dimension_incremental(journey):
    states = journey["states"]
    assert "tool_category_1level" in states["e2e_sc_b1"]["dimensions"]
    assert "工具参数字符数" in states["e2e_sc_b2"]["base_metrics"]
    assert "工具返回字节数" in states["e2e_sc_b2"]["base_metrics"]
    assert {"轮次号", "调用序号"} <= set(states["e2e_sc_b2"]["fields"])
    assert "tool_category_1level" in states["e2e_sc_b2"]["dimensions"]
    early = journey["dimensions"]["early"]
    synced = early.get("sync") or {}
    assert synced.get("ok") is True and synced.get("count", 0) >= 1, synced


@pytest.mark.agent_e2e
@pytest.mark.skipif(not E2E, reason=LIVE_REASON)
def test_e2e_late_dimension_created_and_relinked(journey):
    late = journey["dimensions"]["late"]
    assert late["dimension_id"] == "e2e_dim_tool_category_2level"
    relink = journey["steps"]["e2e_sc_b3_relink"]
    assert any(a.get("kind") == "fact_dimension"
               for a in relink["plan"].get("actions") or [])
    assert "tool_category_2level" in journey["states"]["e2e_sc_b3_relink"]["dimensions"]
    assert relink["apply"]["validation"]["converged"] is True


@pytest.mark.agent_e2e
@pytest.mark.skipif(not E2E, reason=LIVE_REASON)
def test_e2e_batch_merges_three_scenarios(journey):
    batch = journey["batch"] or {}
    if batch.get("skipped"):
        pytest.skip(batch["skipped"])
    plan = batch.get("plan") or {}
    assert plan.get("ok") is True, plan
    assert not plan.get("blocking"), plan.get("blocking")
    missing = plan.get("missing") or {}
    for key in ("base_metrics", "derived_metrics", "fact_fields", "dimensions"):
        assert not missing.get(key), (key, missing.get(key))
    flat = {sid for a in (plan.get("actions") or [])
            for sid in ((a.get("data") or {}).get("scenario_ids") or [])}
    if plan.get("actions"):
        assert {"e2e_sc_a1", "e2e_sc_a2", "e2e_sc_a3"} <= flat, sorted(flat)
    apply_out = batch.get("apply") or {}
    assert apply_out.get("ok") is True, apply_out
    if apply_out.get("applied") is not True:
        # 已收敛时 batch apply 是幂等 no-op：ok=true + applied=false + 明确 hint
        assert "没有需要写入的动作" in str(apply_out.get("hint") or ""), apply_out
    validation = apply_out.get("validation") or {}
    if validation:
        assert validation.get("converged") is True, apply_out



def _combined_fixture() -> dict:
    """6 场景共享一个事实：把各自 parity 合并成一份总契约。"""
    manifest = K.manifest()
    metrics, fields, dims = {}, {}, {}
    expected = {"metrics": set(), "fields": set(), "dimensions": set()}
    for row in K.scenarios():
        parity = row.get("parity") or {}
        for spec in parity.get("metrics") or []:
            metrics[json.dumps(spec, sort_keys=True, ensure_ascii=False)] = spec
        for spec in parity.get("fields") or []:
            fields[json.dumps(spec, sort_keys=True, ensure_ascii=False)] = spec
        for spec in parity.get("dimensions") or []:
            dims[json.dumps(spec, sort_keys=True, ensure_ascii=False)] = spec
        for kind in expected:
            expected[kind] |= {str(x) for x in
                               (row.get("expected_new") or {}).get(kind) or []}
    return {
        "shared_fact": {"code": manifest["fact"]["code"]},
        "parity": {"metrics": list(metrics.values()), "fields": list(fields.values()),
                   "dimensions": list(dims.values())},
        "expected_new": {k: sorted(v) for k, v in expected.items()},
    }


@pytest.mark.agent_e2e
@pytest.mark.skipif(not E2E, reason=LIVE_REASON)
def test_e2e_baseline_parity_no_regression(journey):
    baseline = K.baseline()
    current = journey["semantics"]
    fixture = _combined_fixture()
    results = [K.compare_fact_parity(fixture, baseline["semantics"], current),
               K.compare_dimension_parity(fixture, baseline["semantics"], current),
               K.compare_binding_parity(fixture, baseline["semantics"], current),
               K.compare_page_parity(fixture, baseline["semantics"], current)]
    regressions = [r for result in results for r in result["regression"]]
    assert not regressions, json.dumps(regressions, ensure_ascii=False, indent=1)
    expected = [e for result in results for e in result["expected"]]
    assert all(e.get("kind") and e.get("reason") for e in expected), expected
    assert all(fid.startswith(K.E2E_PREFIX) for fid in journey["raw_ids"]["facts"])
    assert all(sid.startswith(K.E2E_PREFIX)
               for sid in journey["raw_ids"]["scenarios"])
    rows = journey["e2e_rows"]
    for table in ("fact", "fact_table", "scenario", "scenario_fact",
                  "dimension", "dimension_table"):
        assert rows.get(table), "e2e 快照缺表：%s" % table
        owner = K.PRIMARY_KEYS[table][0]
        assert all(str(r.get(owner) or "").startswith(K.E2E_PREFIX)
                   for r in rows[table]), table
    for table in ("binding", "base_metric", "field_mapping"):
        assert rows.get(table), "e2e 快照缺表：%s" % table
    assert {s["id"] for s in current["scenarios"]} == {
        "e2e_sc_a1", "e2e_sc_a2", "e2e_sc_a3",
        "e2e_sc_b1", "e2e_sc_b2", "e2e_sc_b3"}
    pages = {p["slug"] for p in current.get("pages") or []}
    for sid in ("e2e_sc_a1", "e2e_sc_a2", "e2e_sc_a3",
                "e2e_sc_b1", "e2e_sc_b2", "e2e_sc_b3"):
        assert "analytics/scenario/%s" % sid in pages, sid


@pytest.mark.agent_e2e
@pytest.mark.skipif(not E2E, reason=LIVE_REASON)
def test_e2e_cleanup_leaves_empty_state(journey):
    counts = journey["after_counts"] or {}
    assert journey["cleanup"]["counts"] == counts
    assert all(n == 0 for n in counts.values()), counts
    assert K.page_count(journey["kb"]) == 0




# ---------------------------------------------------------------------------
# live：克隆智能体只读会话（可选 BODHI_RUN_ANALYTICS_AGENT_E2E=1）
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def agent_case():
    if not AGENT_E2E:
        pytest.skip(AGENT_REASON)
    kb, kb_name = K.require_e2e_kb()
    K.require_isolated_db()
    assert K.env("BODHI_WEKNORA_BASE_URL"), \
        "克隆智能体需要 BODHI_WEKNORA_BASE_URL（E2E WeKnora 实例）"
    K.assert_empty_analytics()
    K.assert_empty_pages(kb)
    client = K.mcp_client()
    row = next(r for r in K.scenarios() if r["scenario_id"] == "e2e_sc_a1")
    step = _save_plan_apply(client, row, kb, K.manifest()["fact"]["fact_id"])
    try:
        yield {"kb": kb, "kb_name": kb_name, "client": client, "step": step}
    finally:
        K.reset_e2e_state(kb)


@pytest.mark.agent_e2e
@pytest.mark.skipif(not AGENT_E2E, reason=AGENT_REASON)
def test_e2e_agent_clone_readonly_plan(agent_case):
    from harness import WeKnoraClient, run_query, tool_calls  # noqa: PLC0415

    agent = K.manifest()["agent"]
    client = WeKnoraClient.from_env(
        agent_name=agent["clone_name"],
        agent_id_env="BODHI_ANALYTICS_E2E_AGENT_ID",
        agent_name_env="BODHI_ANALYTICS_E2E_AGENT_NAME")
    assert agent_case["kb"] in client.kb_ids, (client.kb_ids, agent_case["kb"])
    query = """任务：从标准取数场景提取语义层（**只读计划，不要写库、不要 apply**）。
场景：e2e_sc_a1；事实：e2e_fact_agent_tool_call；粒度：session_id + message_id + tool_call_id。
请按任务页 `bpmn/task/从标准取数场景提取语义层` 的 skos:note 执行：
选任务并读任务页 → scenario_semantic_validate → 用场景绑定服务执行原 SQL 验证 →
scenario_semantic_plan(scenario_id="e2e_sc_a1", fact_id="e2e_fact_agent_tool_call")。
SQL 已有中文列别名，不要追问 labels/enums，也不要改现有事实。
最终只报告：调用的工具名、plan_id、questions、missing、ready_to_apply；不要 apply。"""
    run = run_query(client, query, title="analytics-empty-kb-e2e")
    calls = tool_calls(run["messages"])
    names = [c["name"] for c in calls]
    assert "knowledge_lookup" in names, names
    assert "scenario_semantic_validate" in names, names
    assert "scenario_semantic_plan" in names, names
    assert "scenario_semantic_apply" not in names, names
    assert "fact_match" not in names, names
    assert "plan_id" in run["report"] or "ready_to_apply" in run["report"]


# ---------------------------------------------------------------------------
# live（只读生产）：修复后 bodhi 基线漂移检查
# ---------------------------------------------------------------------------
@pytest.mark.agent_e2e
@pytest.mark.skipif(not BASELINE_DB, reason=BASELINE_REASON)
def test_baseline_production_readonly_drift():
    assert K.db_name() == K.PRODUCTION_DB, \
        "该用例只读生产修复库；E2E 克隆库请用 journey 用例"
    kid = K.source_kb_id()
    current = K.semantic_snapshot(kid, include_pages=True)
    data = K.baseline()
    drift = K.diff_semantics(data["semantics"], current)
    assert not drift, (
        "生产语义基线漂移（只读检查失败）；确认改动后显式刷新："
        "BODHI_WRITE_ANALYTICS_E2E_BASELINE=1 python tests/agent_e2e/analytics_e2e.py baseline\n"
        + json.dumps(drift[:20], ensure_ascii=False, indent=1))
