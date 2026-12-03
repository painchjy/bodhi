#!/usr/bin/env python3
"""`scenario_save` 最小契约 · 纯函数/静态回归（不连库）。

锁住五件事：
1. `fact_table` 主表列兼容：旧库 `is_primary`、新库 `role`、两列并存都能生成正确 upsert；
2. 相似度只在配置表 scenario 内比较（SQL 指纹 + 名称/意图），不因页面相似建/并页；
3. canonical 场景页 slug = `analytics/scenario/<scenario_id>`，SQL 必须进正文；
4. analytics Fact/Dimension/StandardQueryScenario 是投影类：save_knowledge/design_elements
   默认拒写（projection_only），除非显式 projection_write；旧页只交接 audit_purge(slugs=...)；
5. 返回载荷顶层始终带 `scenario_id`（`dry_run` 的 create 预览也一样），
   与 `page.slug` 尾段同值 —— 调用方不用从 slug 反解。
"""
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
for p in (HERE, os.path.join(REPO, "tools", "ke-core"),
          os.path.join(REPO, "tools", "bodhi-mcp")):
    if p not in sys.path:
        sys.path.insert(0, p)

import _helpers as H  # noqa: E402
import ke_scenario as S  # noqa: E402
from srv import elements as E  # noqa: E402


def test_sql_fingerprint_ignores_format_but_keeps_literals():
    sql = "select count(*) as calls from diag.some_fact"
    dirty = "  SELECT count(*) AS calls\nFROM diag.some_fact; -- comment\n"
    assert S.sql_fingerprint(sql) == S.sql_fingerprint(dirty)
    assert S.sql_fingerprint("select 1 where x='A'") != \
        S.sql_fingerprint("select 1 where x='B'")


def test_parse_fact_table_accepts_string_object_list():
    one = S.parse_fact_table("diag.some_fact")[0]
    assert one["source_schema"] == "diag" and one["source_table"] == "some_fact"
    second = S.parse_fact_table({"schema": "diag", "table": "dim_fact",
                                 "is_primary": True})[0]
    assert second["role"] == "primary"
    items = S.parse_fact_table([{"table": "a_fact", "role": "detail"},
                                "b.c_fact"])
    assert [x["source_table"] for x in items] == ["a_fact", "c_fact"]
    assert items[0]["role"] == "detail" and items[1]["source_schema"] == "b"


def test_primary_role_supports_old_and_new_columns():
    assert S.primary_role({"role": "primary", "is_primary": False}) == "primary"
    assert S.primary_role({"is_primary": "t"}) == "primary"
    assert S.primary_role({"is_primary": True}) == "primary"
    assert S.primary_role({"is_primary": False}) == "secondary"
    assert S.primary_role({"role": "detail", "is_primary": True}) == "detail"
    assert S.primary_role({}) == "secondary"


def test_fact_table_upsert_sql_compat_matrix():
    data = {"fact_id": "fact_x", "table_id": "x", "source_schema": "d",
            "source_table": "t", "role": "primary", "grain_keys": ["id"]}
    legacy = S._fact_table_upsert_sql(data, {"role": False, "is_primary": True})
    legacy_cols = legacy.split("VALUES")[0]
    assert "is_primary" in legacy_cols and "role" not in legacy_cols
    assert "true" in legacy
    both = S._fact_table_upsert_sql(data, {"role": True, "is_primary": True})
    both_cols = both.split("VALUES")[0]
    assert "role" in both_cols and "is_primary" in both_cols
    assert "'primary'" in both and "true" in both
    new = S._fact_table_upsert_sql(data, {"role": True, "is_primary": False})
    new_cols = new.split("VALUES")[0]
    assert "role" in new_cols and "is_primary" not in new_cols
    assert "'primary'" in new


def test_compare_scenarios_create_update_ambiguous():
    sql = "select 1 as x from a.f"
    rows = [{"scenario_id": "sc_old", "name": "工具调用分析",
             "description": "", "service_id": "svc_a", "source_sql": sql}]
    exact = S.compare_scenarios(rows, name="任意名字", source_sql=sql,
                                service_id="svc_a")
    assert exact["decision"] == "update" and exact["scenario_id"] == "sc_old"
    assert exact["reason"] == "exact_sql_hash"
    explicit = S.compare_scenarios(rows, name="新名字", source_sql="select 2",
                                   service_id="svc_a", scenario_id="sc_new")
    assert explicit["decision"] == "create" and explicit["scenario_id"] == "sc_new"
    similar = S.compare_scenarios(rows, name="工具调用分析", source_sql="select 3",
                                  service_id="svc_a")
    assert similar["decision"] == "update"
    assert similar["reason"] == "name_intent_similarity"
    twin = [dict(rows[0]), dict(rows[0], scenario_id="sc_twin")]
    ambiguous = S.compare_scenarios(twin, name="工具调用分析", source_sql="select 3",
                                   service_id="svc_a")
    assert ambiguous["decision"] == "ambiguous"
    assert ambiguous["requires_user_confirmation"]
    other = S.compare_scenarios(rows, name="完全不同的场景", source_sql="select 4",
                                service_id="svc_b")
    assert other["decision"] == "create"
    multi_sql = [dict(rows[0]), dict(rows[0], scenario_id="sc_twin")]
    dup = S.compare_scenarios(multi_sql, name="任意", source_sql=sql,
                              service_id="svc_a")
    assert dup["decision"] == "ambiguous" and dup["reason"] == "exact_sql_hash_multi"


def test_canonical_slug_and_page_body_contains_sql():
    sql = 'select count(*) as "调用次数" from diag.agent_tool_call_fact'
    spec = {"scenario_id": "sc_demo", "name": "演示场景",
            "description": "演示", "source_sql": sql, "sql_semantics": {}}
    verification = {"ok": True, "service_name": "svc_x", "service_id": "svc_x",
                    "row_count": 3, "truncated": False}
    cleanup = S._cleanup_payload("kb-1", ["analytics/scenario/old"])
    page = S._scenario_page_from_spec("kb-1", spec, verification, "create", cleanup)
    assert S.canonical_slug("sc_demo") == page["slug"] == "analytics/scenario/sc_demo"
    assert page["mode"] == "entity"
    assert page["_sql_in_body"] is True
    body = S.page_body("kb-1", page)
    assert sql in body, body[:800]
    assert "audit_purge" in body
    assert page["attributes"]["analytics:sqlStatement"] == sql


def test_dry_run_create_exposes_top_level_scenario_id():
    """dry_run 的 create 预览也要能从顶层拿到 `sc_<hash>`，且与 page.slug 尾段一致。"""
    src = H.read(os.path.join(REPO, "tools", "ke-core", "ke_scenario.py"))
    start = src.index("    result = {")
    block = src[start:src.index("\n    }\n", start)]
    assert re.search(r'^\s+"scenario_id": sid,\s*$', block, re.M), block[:400]
    # dry_run 分支只能合并 result（dict(result, ...)），不能另造载荷把新键丢掉
    dry = src[src.index("    if not apply:\n"):src.index("    # ---- apply ----")]
    assert "dict(result," in dry, dry[:300]
    assert "= {" not in dry, dry[:300]
    # create 的 sid 就是配置/页面同一个 sc_<hash>；slug 尾段 == scenario_id
    sid = S._new_scenario_id("演示场景", "", "svc_x")
    assert re.fullmatch(r"sc_[0-9a-f]{12}", sid), sid
    assert S.canonical_slug(sid) == "analytics/scenario/" + sid
    assert ('sid = _s(comparison.get("scenario_id")) or '
            '_new_scenario_id(name, intent, svc_id)') in src


def test_cleanup_only_reports_legacy_slugs_no_new_tool():
    sql = "select 1 as x from a.f"
    canonical = "analytics/scenario/sc_new"
    rows = [
        {"slug": canonical, "title": "标准取数场景：演示", "page_metadata": "{}"},
        {"slug": "analytics/scenario/old_locator",
         "title": "随便", "page_metadata": "{}"},
        {"slug": "analytics/scenario/old_title",
         "title": "标准取数场景：演示", "page_metadata": "{}"},
        {"slug": "analytics/scenario/old_sql", "title": "另一个标题",
         "page_metadata": json.dumps({"ontology": {"attributes": {
             "analytics:sqlStatement": sql}}})},
        {"slug": "analytics/scenario/unrelated", "title": "无关",
         "page_metadata": json.dumps({"ontology": {"attributes": {
             "analytics:sqlStatement": "select 9"}}})},
    ]
    legacy = S.legacy_slugs_from_pages(
        rows, "sc_new", name="演示", source_sql=sql,
        source_locator="page:analytics/scenario/old_locator")
    assert legacy == ["analytics/scenario/old_locator",
                      "analytics/scenario/old_sql",
                      "analytics/scenario/old_title"], legacy
    cleanup = S._cleanup_payload("kb-1", legacy)
    assert cleanup["legacy_slugs"] == legacy
    assert cleanup["handoff"]["tool"] == "audit_purge"
    assert cleanup["handoff"]["dry_run"]["slugs"] == legacy
    assert "analytics_pages_cleanup" not in H.tool_definitions()


def test_projection_only_guard_is_class_based():
    for cls in ("analytics:Fact", "analytics:Dimension",
                "analytics:StandardQueryScenario"):
        bad = E.projection_only_violation({"name": "x", "type": cls})
        assert bad and bad["kind"] == "projection_only" and bad["blocking"], (cls, bad)
        assert E.projection_only_violation({"name": "x", "type": cls},
                                           projection_write=True) is None
    assert E.projection_only_violation({"name": "x", "type": "bmm:Goal"}) is None


def test_save_knowledge_wires_projection_write():
    src = H.read(os.path.join(REPO, "tools", "bodhi-mcp", "srv", "knowledge_write.py"))
    assert "projection_only_violation" in src
    assert "projection_write=projection_write" in src
    assert 'error": "projection_only"' in src
    handler = H.read(os.path.join(REPO, "tools", "bodhi-mcp", "srv", "handlers", "write.py"))
    assert 'projection_write=bool(args.get("projection_write", False))' in handler


def test_tool_contract_has_scenario_save():
    tools = H.tool_definitions()
    assert "scenario_save" in tools, sorted(tools)
    schema = tools["scenario_save"]
    props = schema.get("properties") or {}
    for key in ("kb_id", "name", "source_sql", "service_name", "service_id",
                "fact_table", "fact_id", "grain", "dry_run", "confirm"):
        assert key in props, (key, sorted(props))
    assert schema.get("required") == ["kb_id", "name", "source_sql"]
    assert "scenario_save" in H.dispatcher_names()
    assert "analytics_pages_cleanup" not in tools


def main() -> int:
    checks = {}
    for fn in (test_sql_fingerprint_ignores_format_but_keeps_literals,
               test_parse_fact_table_accepts_string_object_list,
               test_primary_role_supports_old_and_new_columns,
               test_fact_table_upsert_sql_compat_matrix,
               test_compare_scenarios_create_update_ambiguous,
               test_canonical_slug_and_page_body_contains_sql,
               test_dry_run_create_exposes_top_level_scenario_id,
               test_cleanup_only_reports_legacy_slugs_no_new_tool,
               test_projection_only_guard_is_class_based,
               test_save_knowledge_wires_projection_write,
               test_tool_contract_has_scenario_save):
        try:
            fn()
            checks[fn.__name__] = True
        except Exception as exc:  # noqa: BLE001
            checks[fn.__name__] = False
            print("✗ %s: %r" % (fn.__name__, exc))
    return H.report(checks, "scenario_save 最小契约")


if __name__ == "__main__":
    sys.exit(main())

