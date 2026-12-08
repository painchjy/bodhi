#!/usr/bin/env python3
"""自助取数分析 · 语义配置/页面投影回归（静态，不连库）。

验证：
1. 配置 schema 18 张表 / 8 个视图，dimension_value、dimension_mapping 已删除；
2. Fact↔Dimension 只保留语义键（fact_key/dimension_key/join_type），工具分类只挂在工具调用事实；
3. 维度成员键 + 层级公式（formula_kind/formula_params）在维度侧定义；
4. 页面只写语义，物理映射提示走 mapping_lookup / 管理台；
5. MCP 服务页只投影 active 服务；
6. Schema v1.5：fact_table.role、mcp_service.service_name 唯一、死字段清理；
7. Schema v1.6：018 指标度量表达式、可加性范围、事实字段语义角色；
8. Schema v1.7：021 fact/dimension ↔ KB 多对多投影（回填 wiki_pages 关系）+ 自动 fanout。

跑法：`python3 tests/test_analytics_config.py`
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _helpers as H  # noqa: E402

SQL_DIR = os.path.join(H.REPO, "sql", "analytics")
SCHEMA = os.path.join(SQL_DIR, "001_schema.sql")
SEED = os.path.join(SQL_DIR, "002_seed.sql")
MIGRATION = os.path.join(SQL_DIR, "008_semantic_refactor.sql")
VIEWS = os.path.join(SQL_DIR, "009_semantic_views.sql")
MAPPING_VIEW = os.path.join(SQL_DIR, "011_mapping_interface.sql")
FACT_TABLE = os.path.join(SQL_DIR, "012_fact_table_join.sql")
DIM_TABLE = os.path.join(SQL_DIR, "013_dimension_table.sql")
MIGRATION_V15 = os.path.join(SQL_DIR, "016_analytics_v15.sql")
MIGRATION_017 = os.path.join(SQL_DIR, "017_scenario_sql_semantics.sql")
MIGRATION_018 = os.path.join(SQL_DIR, "018_metric_semantics.sql")
MIGRATION_019 = os.path.join(SQL_DIR, "019_attribution.sql")
MIGRATION_020 = os.path.join(SQL_DIR, "020_drop_legacy_answers.sql")
MIGRATION_021 = os.path.join(SQL_DIR, "021_kb_projection.sql")
INIT_DB = os.path.join(H.REPO, "deploy", "packages", "02-mcp-server", "init-db.sh")
ADMIN = os.path.join(H.REPO, "tools", "analytics-admin", "server.py")
DIAG_SCHEMA = os.path.join(H.REPO, "sql", "diag", "001_schema.sql")
DIAG_EXAMPLES = os.path.join(H.REPO, "sql", "diag", "003_examples.sql")
KE_CORE = os.path.join(H.REPO, "tools", "ke-core")
if KE_CORE not in sys.path:
    sys.path.insert(0, KE_CORE)


def main() -> int:
    schema = H.read(SCHEMA)
    seed = H.read(SEED)
    migration = H.read(MIGRATION)
    views_text = H.read(VIEWS)
    mapping_view = H.read(MAPPING_VIEW)
    fact_table_sql = H.read(FACT_TABLE)
    dim_table_sql = H.read(DIM_TABLE)
    v15_sql = H.read(MIGRATION_V15)
    v17_sql = H.read(MIGRATION_017)
    v18_sql = H.read(MIGRATION_018)
    v19_sql = H.read(MIGRATION_019)
    v20_sql = H.read(MIGRATION_020)
    v21_sql = H.read(MIGRATION_021) if os.path.exists(MIGRATION_021) else ""
    init_db = H.read(INIT_DB)
    semantic_code = H.read(os.path.join(KE_CORE, "ke_semantic.py"))
    semantic_sql_code = H.read(os.path.join(KE_CORE, "ke_semantic_sql.py"))
    admin_code = H.read(ADMIN)
    diag_schema = H.read(DIAG_SCHEMA)
    diag_examples = H.read(DIAG_EXAMPLES)
    code = H.read(os.path.join(KE_CORE, "ke_analytics.py"))

    tables = set(re.findall(
        r"CREATE TABLE IF NOT EXISTS analytics\.([a-z_]+)",
        schema + "\n" + v19_sql))
    views = set(re.findall(
        r"CREATE (?:OR REPLACE )?VIEW analytics\.([a-z_]+)",
        schema + "\n" + v19_sql))
    expected_tables = {
        "dimension", "dimension_level", "dimension_attribute", "dimension_table",
        "fact", "fact_dimension", "fact_table", "base_metric", "derived_metric",
        "fact_field", "mcp_service", "binding", "field_mapping", "enum_mapping",
        "scenario", "scenario_join", "scenario_filter", "scenario_fact",
        "fact_relation", "derived_metric_operand", "metric_trace",
        "kb_projection",
    }
    expected_views = {
        "v_fact_dimension_path", "v_metric_catalog", "v_dimension_spec",
        "v_fact_spec", "v_binding_detail", "v_scenario_detail", "v_scenario_fact",
        "v_mapping_interface", "v_fact_relation", "v_metric_trace",
    }
    db_check = re.search(
        r"database_type text NOT NULL\s+CHECK \(database_type IN \(([^)]+)\)\)", schema)
    db_types = set(re.findall(r"'([a-z]+)'", db_check.group(1))) if db_check else set()
    expected_db_types = {"oceanbase", "gaussdb", "hetu", "postgresql", "mysql"}

    fd_rows = set(re.findall(
        r"\('(fact_[a-z_]+)', '(dim_[a-z_0-9]+)'", seed))
    expected_pairs = {
        ("fact_agent_tool_call", "dim_tool_category_2level"),
        ("fact_agent_tool_call", "dim_tool_category_1level"),
        ("fact_agent_tool_call", "dim_agent"),
        ("fact_agent_tool_call", "dim_model"),
        ("fact_agent_tool_call", "dim_session"),
        ("fact_agent_tool_call", "dim_time"),
        ("fact_agent_turn", "dim_agent"),
        ("fact_agent_turn", "dim_model"),
        ("fact_agent_turn", "dim_session"),
        ("fact_agent_turn", "dim_time"),
    }
    level_formulas = (
        "formula_kind = 'date'" in migration
        and "formula_kind = 'hour'" in migration
        and '"timezone":"Asia/Shanghai"' in migration)
    physical_mapping = all(x in migration for x in
                           ("'bind_dim_tool_category_1level'", "'diag', 'tool_dimension'",
                            "'diag', 'tool_problem_dimension'"))

    def table_block(name: str) -> str:
        found = re.search(
            r"CREATE TABLE IF NOT EXISTS analytics\.%s \((.*?)\n\);" % name,
            schema, re.S)
        return found.group(1) if found else ""

    # Schema v1.5：role 取代 is_primary；死字段不再出现在表定义中。
    fact_table_block = table_block("fact_table")
    v15_clean = (
        "role           text NOT NULL DEFAULT 'secondary'" in fact_table_block
        and "CHECK (role IN ('primary', 'secondary', 'detail'))" in fact_table_block
        and "is_primary" not in schema
        and "is_primary" not in fact_table_sql
        and "ux_fact_table_primary_role" in schema
        and "WHERE role = 'primary' AND status = 'active'" in schema
        and "ux_fact_table_primary_role" in v15_sql
        and "is_primary" in v15_sql
    )
    dead_columns_ok = (
        "\n    format" not in table_block("base_metric")
        and "\n    format" not in table_block("derived_metric")
        and "\n    dependencies" not in table_block("derived_metric")
        and "\n    metadata_hash" not in table_block("binding")
        and "\n    note" not in table_block("field_mapping")
        and "\n    physical_label" not in table_block("enum_mapping")
        and "table_role" not in schema
        and "table_role" not in dim_table_sql
    )
    v15_migration_ok = all(x in v15_sql for x in (
        "ADD COLUMN IF NOT EXISTS role",
        "DROP COLUMN IF EXISTS is_primary",
        "DROP COLUMN IF EXISTS table_role",
        "DROP COLUMN IF EXISTS format",
        "DROP COLUMN IF EXISTS dependencies",
        "DROP COLUMN IF EXISTS metadata_hash",
        "DROP COLUMN IF EXISTS note",
        "DROP COLUMN IF EXISTS physical_label",
        "IF NOT EXISTS (SELECT 1 FROM pg_indexes",
        "RAISE EXCEPTION",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_mcp_service_name",
    ))


    # 页面投影（纯函数）
    import ke_analytics  # noqa: E402
    import ke_semantic  # noqa: E402

    write_sql = {
        "fact_table": ke_semantic._action_sql({
            "kind": "fact_table",
            "data": {"fact_id": "f", "table_id": "t", "source_schema": "s",
                     "source_table": "tt", "role": "primary",
                     "grain_keys": ["k"], "sort_order": 10}}),
        "base_metric": ke_semantic._action_sql({
            "kind": "base_metric",
            "data": {"metric_id": "m", "fact_id": "f", "code": "c", "name": "n"}}),
        "derived_metric": ke_semantic._action_sql({
            "kind": "derived_metric",
            "data": {"metric_id": "m", "fact_id": "f", "code": "c", "name": "n"}}),
        "binding": ke_semantic._action_sql({
            "kind": "binding",
            "data": {"binding_id": "b", "object_id": "f", "service_id": "s"}}),
        "field_mapping": ke_semantic._action_sql({
            "kind": "field_mapping",
            "data": {"mapping_id": "m", "binding_id": "b"}}),
        "enum_mapping": ke_semantic._action_sql({
            "kind": "enum_mapping",
            "data": {"enum_id": "e", "binding_id": "b"}}),
    }
    write_v15_ok = (
        "role" in write_sql["fact_table"]
        and "is_primary" not in write_sql["fact_table"]
        and "format" not in write_sql["base_metric"]
        and "format" not in write_sql["derived_metric"]
        and "dependencies" not in write_sql["derived_metric"]
        and "metadata_hash" not in write_sql["binding"]
        and "note" not in write_sql["field_mapping"]
        and "physical_label" not in write_sql["enum_mapping"]
    )
    metric_semantics_ok = (
        all(x in table_block("base_metric") for x in
            ("measure_expression", "measure_field_id", "additivity_scope",
             "filter_description", "metric_grain", "synonyms"))
        and all(x in table_block("derived_metric") for x in
                ("metric_grain", "synonyms"))
        and all(x in table_block("fact_field") for x in
                ("semantic_role", "unit", "synonyms", "is_nullable", "value_domain"))
        and all(x in v18_sql for x in
                ("measure_expression", "measure_field_id", "additivity_scope",
                 "filter_description", "metric_grain", "synonyms",
                 "semantic_role"))
        and "measure_expression" in write_sql["base_metric"]
        and "metric_grain" in write_sql["derived_metric"]
    )
    role_helper_ok = (
        ke_semantic._table_role({"role": "primary"}) == "primary"
        and ke_semantic._table_role({"role": "detail"}) == "detail"
        and ke_semantic._table_role({"role": "bogus"}) == "secondary"
        and ke_semantic._table_role({}) == "secondary"
    )
    code_v15_ok = (
        "is_primary" not in semantic_code
        and "is_primary" not in code
        and "is_primary" not in admin_code
        and "_table_role" in semantic_code
        and "source_table, role" in code
        and "source_table, role" in admin_code
    )
    # Schema v1.7：KB 投影关系（fact/dimension 多对多；scenario 不登记）
    kb_block = table_block("kb_projection")
    kb_projection_ok = (
        "kb_id" in kb_block and "object_type" in kb_block
        and "object_id" in kb_block and "status" in kb_block
        and "source" in kb_block
        and "created_at" in kb_block and "updated_at" in kb_block
        and "PRIMARY KEY (kb_id, object_type, object_id)" in kb_block
        and "CHECK (object_type IN ('fact', 'dimension'))" in kb_block
        and "CHECK (status IN ('active', 'inactive'))" in kb_block
        and "CHECK (source IN ('manual', 'backfill', 'sync'))" in kb_block
        and "'scenario'" not in kb_block
        and "ix_kb_projection_object" in schema
        and "trg_kb_projection_updated" in schema
    )
    kb_migration_ok = all(x in v21_sql for x in (
        "CREATE TABLE IF NOT EXISTS analytics.kb_projection",
        "PRIMARY KEY (kb_id, object_type, object_id)",
        "CREATE OR REPLACE FUNCTION analytics.touch_updated_at()",
        "to_regclass('wiki_pages')",
        "ON CONFLICT (kb_id, object_type, object_id) DO NOTHING",
        "JOIN analytics.fact f ON (''analytics/fact/'' || f.code) = wp.slug",
        "JOIN analytics.dimension d ON (''analytics/dimension/'' || d.code) = wp.slug",
        "wp.knowledge_base_id::text",
        "deleted_at",
        "GET DIAGNOSTICS",
    ))
    kb_api_ok = all(x in code for x in (
        "def kb_ids_for_object", "def list_kb_objects",
        "def upsert_kb_projection", "def sync_projection",
        "def _projection_targets", "def _kb_projection_sql",
        "def _semantic_edges_for_kb", "def _sync_kb",
        "analytics.kb_projection",
        "ON CONFLICT (kb_id, object_type, object_id) DO UPDATE",
        "scenario_requires_explicit_kb",
        "no_projection",
    ))
    kb_scenario_boundary_ok = (
        "'scenario'" not in kb_block
        and 'KB_OBJECT_TYPES = ("fact", "dimension")' in code
        and 'objects["scenario"] = list_ids("scenario")' in code
        and "if explicit:" in code
    )
    kb_edges_ok = (
        "ANALYTICS_REL_TYPES" in code
        and "analytics:factRelation" in code
        and "_semantic_edges_for_kb" in code
        and "_delete_analytics_edges" in code
        and "knowledge_base_id=%s" in code
    )
    fact = {
        "fact_id": "fact_x", "code": "x", "name": "XFact", "grain": "k",
        "description": "示例事实",
        "mapping_services": [{"service_id": "svc_x", "service_name": "db_x",
                              "database_type": "postgresql"}],
        "base_metrics": [{"name": "基础A", "code": "a", "aggregation": "sum",
                          "measure_expression": "v", "additivity": "additive",
                          "unit": "次", "filter_expression": "", "description": ""}],
        "derived_metrics": [{"name": "派生B", "code": "b", "expression_language": "pseudo",
                             "expression": "a / 2", "unit": "%", "description": ""}],
        "fact_fields": [{"name": "字段C", "code": "c", "data_type": "text",
                         "role": "key", "is_enum": False, "description": ""}],
        "dimensions": [
            {"dimension_code": "d2", "dimension_name": "维度2层",
             "fact_key": "tool_code", "dimension_key": "tool_code", "join_type": "left",
             "role": "group_by", "level_count": 2, "level_names": ["层1", "层2"]},
            {"dimension_code": "d1", "dimension_name": "维度1层",
             "fact_key": "event_time", "dimension_key": "event_time", "join_type": "none",
             "role": "group_by", "level_count": 1, "level_names": ["层1"]},
        ],
    }
    page = ke_analytics._page_of("fact", fact)
    content = page["wiki_content"]
    page_ok = (page["page_type"] == "analytics:Fact"
               and "## 粒度键" in content
               and "## 基础指标" in content and "## 派生指标" in content
               and "## 度量字段" in content
               and "## 描述字段" in content and "## 维度键（语义）" in content
               and "## 溯源关系" in content and "## 指标溯源" in content
               and "## 运算数" in content
               and "sum(v)" in content and "可加性" in content
               and "同义词/别名" in content
               and "tool_code" in content and "event_time" in content
               and "left" in content and ke_analytics.PUBLIC_PROMPT in content
               and "mapping_object_type: `fact`" in content
               and "mapping_object_id: `fact_x`" in content
               and "mappingServiceId=`svc_x`" in content
               and page["attributes"].get("analytics:mappingObjectType") == "fact"
               and page["attributes"].get("analytics:mappingObjectId") == "fact_x"
               and "diag." not in content)

    # value_domain 只做值域说明：度量/描述字段表格展示，空值显示“—”；
    # 枚举物理值映射仍走 enum_mapping，不合并进事实字段表。
    fact_vd = dict(fact)
    fact_vd["fact_fields"] = [
        {"name": "度量D", "code": "d", "data_type": "numeric",
         "semantic_role": "measure", "unit": "次", "value_domain": "非负整数",
         "description": "度量说明"},
        {"name": "字段E", "code": "e", "data_type": "text",
         "semantic_role": "descriptive", "unit": "", "value_domain": "",
         "is_enum": True, "description": "描述说明"},
    ]
    vd_content = ke_analytics._page_of("fact", fact_vd)["wiki_content"]
    vd_ok = (
        "| 字段 | 同义词/别名 | 编码 | 类型 | 单位 | 值域 | 说明 |" in vd_content
        and "| 字段 | 同义词/别名 | 编码 | 类型 | 语义角色 | 单位 | 值域 | 枚举 | 说明 |"
            in vd_content
        and "| 度量D | — | d | numeric | 次 | 非负整数 | 度量说明 |" in vd_content
        and "| 字段E | — | e | text | descriptive | — | — | 是 | 描述说明 |" in vd_content)

    dim = {
        "dimension_id": "dim_x", "code": "x", "name": "X维度", "member_key": "tool_code",
        "description": "示例维度",
        "mapping_services": [{"service_id": "svc_x", "service_name": "db_x",
                              "database_type": "postgresql"}],
        "levels": [{"level_no": 1, "level_name": "日期", "attribute_code": "event_date",
                    "formula_kind": "date", "formula_params": {"timezone": "Asia/Shanghai"}}],
        "attributes": [{"attribute_code": "k", "name": "键", "data_type": "text",
                        "is_enum": False}],
        "facts": [{"fact_code": "x", "fact_name": "XFact", "fact_key": "tool_code",
                   "dimension_key": "tool_code", "join_type": "left"}],
    }
    dim_page = ke_analytics._page_of("dimension", dim)
    dim_ok = (dim_page["page_type"] == "analytics:Dimension"
              and "成员键" in dim_page["wiki_content"]
              and "计算方式" in dim_page["wiki_content"]
              and "date" in dim_page["wiki_content"]
              and "使用该维度的事实" in dim_page["wiki_content"]
              and "## 分类值" not in dim_page["wiki_content"]
              and "mapping_object_type: `dimension`" in dim_page["wiki_content"]
              and "mapping_object_id: `dim_x`" in dim_page["wiki_content"]
              and "mappingServiceId=`svc_x`" in dim_page["wiki_content"]
              and dim_page["attributes"].get("analytics:mappingObjectId") == "dim_x"
              and "diag." not in dim_page["wiki_content"]
              and ke_analytics.PUBLIC_PROMPT in dim_page["wiki_content"])

    service = ke_analytics._service_page({
        "service_id": "svc_x", "service_name": "db_x", "database_type": "postgresql",
        "scope": "scope", "capabilities": "run_select", "description": "示例服务",
        "objects": [{"object_type": "fact", "object_name": "XFact",
                     "binding_type": "self_service"}],
    })
    service_ok = (service["page_type"] == "agent:MCPService"
                  and service["slug"] == "agent/mcpservice/db_x"
                  and "mapping_service_id: `svc_x`" in service["wiki_content"]
                  and "database_type: `postgresql`" in service["wiki_content"]
                  and "使用该服务的对象" in service["wiki_content"]
                  and service["attributes"].get("analytics:mappingServiceId") == "svc_x"
                  and ke_analytics.PUBLIC_PROMPT in service["wiki_content"])

    scenario_spec = {
        "scenario_id": "s", "name": "S", "description": "d", "database_type": "hetu",
        "source_locator": "page:x", "source_sql": "select 1",
        "sql_semantics": {"version": 1, "answers": {"labels": {"a": "甲"}},
                          "definitions": {"fact": {"code": "x"}}},
        "filters": [{"seq": 1, "schema_name": "x", "table_name": "t", "column_name": "c",
                     "expression": "= 1", "meaning": "m", "required": True}],
        "joins": [{"seq": 1, "left_schema": "x", "left_table": "a", "left_column": "k",
                   "right_schema": "x", "right_table": "b", "right_column": "k",
                   "join_type": "left", "condition": "k", "note": ""}],
    }
    scenario = ke_analytics.render_scenario_page(scenario_spec)
    scenario_page = ke_analytics._page_of("scenario", scenario_spec)

    formula = ke_analytics.render_formula(
        "hour", "postgresql", "event_time", '{"timezone":"Asia/Shanghai"}')
    formula_mysql = ke_analytics.render_formula(
        "date", "mysql", "event_time", '{"timezone":"Asia/Shanghai"}')
    formula_ok = ("extract(hour from" in formula and "AT TIME ZONE" in formula
                  and "CONVERT_TZ" in formula_mysql)

    checks = {
        "表 = 22（实际 %d）" % len(tables): tables == expected_tables,
        "已删除 dimension_value/dimension_mapping":
            "CREATE TABLE IF NOT EXISTS analytics.dimension_value" not in schema
            and "CREATE TABLE IF NOT EXISTS analytics.dimension_mapping" not in schema,
        "视图 = 10（实际 %s）" % ",".join(sorted(views)): views == expected_views,
        "009 视图 = 3":
            all(v in views_text for v in
                ("v_fact_dimension_path", "v_dimension_spec", "v_fact_spec")),
        "database_type = 5 类（实际 %s）" % sorted(db_types): db_types == expected_db_types,
        "事实维度语义关系（实际 %s）" % sorted(fd_rows): fd_rows == expected_pairs,
        "事实维度主键 = (fact_id,dimension_id)":
            "PRIMARY KEY (fact_id, dimension_id)" in schema,
        "维度成员键 + 公式": "member_key" in schema and "formula_kind" in schema
                            and "formula_params" in schema and level_formulas,
        "物理映射复用 binding/field_mapping": physical_mapping,
        "工具体系只有 2 个分类维度": "'dim_tool'" not in seed and
            "dim_tool" not in {r[1] for r in fd_rows},
        "binding_scenario 已替换为 scenario_fact": "binding_scenario" not in schema
            and "scenario_fact" in schema
            and "scenario_fact" in seed,
        "事实页语义化": page_ok,
        "事实页字段值域（空值 —，枚举映射独立）": vd_ok,
        "维度页语义化": dim_ok,
        "MCP 服务页只写 active 服务": service_ok,
        "场景页含数据库类型/筛选/关联": ("河图" in scenario and "## 固定筛选" in scenario
                                        and "## 关联路径" in scenario
                                        and "来源 SQL" not in scenario),
        "场景页 entity + 数据属性/note":
            scenario_page["mode"] == "entity"
            and scenario_page["attributes"].get("analytics:sqlStatement") == "select 1"
            and '"version": 1' in scenario_page["attributes"].get("analytics:sqlSemantics", "")
            and "## 固定筛选" in scenario_page["attributes"].get("skos:note", "")
            and "## 关联路径" in scenario_page["attributes"].get("skos:note", "")
            and "来源 SQL" not in scenario_page["attributes"].get("skos:note", ""),
        "scenario 表有 sql_semantics（无旧列名）": (
            "sql_semantics  jsonb" in schema
            and "ADD COLUMN IF NOT EXISTS sql_semantics" in schema
            and "semantic_json" not in schema),
        "公式渲染按 database_type 分支": formula_ok,
        "统一走 write_knowledge（不再 PG-only）":
            "write_knowledge" in code and "_update_existing_page" not in code,
        "图边重建 + 服务关系": "objectUsesMcpService" in code
                              and "factUsesDimension" in code and "edge_cleanup" in code,
        "diag 维度数据源存在": "tool_dimension" in diag_schema
                              and "tool_problem_dimension" in diag_schema
                              and "agent_tool_call" in diag_examples,
        "mapping_lookup 状态化": all(x in code for x in
                                    ("mapping_object_type", "mapping_object_id",
                                     "formula_only", "\"missing\"")) and
                                 'out["ok"] = True' not in code,
        "映射接口只读视图": "v_mapping_interface" in mapping_view and
                            "formula_only" in mapping_view,
        "管理台映射接口": "/api/mapping-interface" in admin_code and
                          "v_mapping_interface" in admin_code,
        "管理台含 dimension_table": '"dimension_table"' in admin_code,
        "管理台含归因三表": all(x in admin_code for x in (
            '"fact_relation"', '"derived_metric_operand"', '"metric_trace"')),
        "管理台含 KB 投影关系": all(x in admin_code for x in (
            '"kb_projection"', "/api/kb-projection",
            "upsert_kb_projection", "list_kb_objects")),
        "fact_table 组成": "CREATE TABLE IF NOT EXISTS analytics.fact_table" in schema
                           and "fact_table" in fact_table_sql,
        "事实字段不映射维表": "DELETE FROM analytics.field_mapping" in fact_table_sql
                              and "fact_source_not_fact_table" in code,
        "scenario_join 只事实表": "scenario_join_not_fact_table" in code
                                  and "scenario_join" in fact_table_sql,
        "多事实表示例": "fact_agent_tool_context" in fact_table_sql
                        and "'agent_turn_fact'" in fact_table_sql
                        and "'agent_tool_call_fact'" in fact_table_sql,
        "维度视图登记": "CREATE TABLE IF NOT EXISTS analytics.dimension_table" in schema
                        and "'tool_dimension_all'" in dim_table_sql
                        and "'tool_problem_dimension_all'" in dim_table_sql,
        "语义提取工具边界": all(x in semantic_code for x in
                                ("scenario_semantic_plan", "scenario_semantic_apply",
                                 "scenario_semantic_validate", "confirm",
                                 "plan_stale", "needs_confirmation"))
                            and "ke_semantic_sql" in semantic_code,
        "SQL 扫描器拒绝不支持语法": all(
            x in semantic_sql_code for x in
            ("unsupported_cte", "unsupported_%s", "split_top_level",
             "normalize_expression", '"union"')),
        "Schema v1.5：fact_table.role + primary 部分唯一索引": v15_clean,
        "Schema v1.5：死字段从 001 清理": dead_columns_ok,
        "016 v1.5 幂等迁移": os.path.exists(MIGRATION_V15) and v15_migration_ok,
        "017 scenario.semantic_json -> sql_semantics 幂等迁移":
            os.path.exists(MIGRATION_017)
            and all(x in v17_sql for x in (
                "RENAME COLUMN semantic_json TO sql_semantics",
                "ADD COLUMN sql_semantics",
                "DROP VIEW IF EXISTS analytics.v_scenario_detail",
                "s.sql_semantics")),
        "017 在 015 前执行（init-db 顺序）":
            "017_scenario_sql_semantics.sql" in init_db
            and "015_golden_semantic_definitions.sql" in init_db
            and init_db.index("017_scenario_sql_semantics.sql")
            < init_db.index("015_golden_semantic_definitions.sql"),
        "018 指标/字段语义迁移": metric_semantics_ok,
        "018 在 016 后执行（init-db 顺序）":
            "016_analytics_v15.sql" in init_db
            and "018_metric_semantics.sql" in init_db
            and init_db.index("016_analytics_v15.sql")
            < init_db.index("018_metric_semantics.sql"),
        "019 归因三表/两视图": all(x in v19_sql for x in (
            "CREATE TABLE IF NOT EXISTS analytics.fact_relation",
            "CREATE TABLE IF NOT EXISTS analytics.derived_metric_operand",
            "CREATE TABLE IF NOT EXISTS analytics.metric_trace",
            "CREATE VIEW analytics.v_fact_relation",
            "CREATE VIEW analytics.v_metric_trace")),
        "019 在 018 后执行（init-db 顺序）":
            "018_metric_semantics.sql" in init_db
            and "019_attribution.sql" in init_db
            and init_db.index("018_metric_semantics.sql")
            < init_db.index("019_attribution.sql"),
        "020 清理旧场景 answers（init-db 顺序）":
            os.path.exists(MIGRATION_020)
            and "sql_semantics - 'answers'" in v20_sql
            and "020_drop_legacy_answers.sql" in init_db
            and init_db.index("019_attribution.sql")
            < init_db.index("020_drop_legacy_answers.sql"),
        "021 KB 投影关系表（仅 fact/dimension）": kb_projection_ok,
        "021 幂等回填 wiki_pages 关系": kb_migration_ok,
        "021 在 020 后执行（init-db 顺序）":
            os.path.exists(MIGRATION_021)
            and "021_kb_projection.sql" in init_db
            and init_db.index("020_drop_legacy_answers.sql")
            < init_db.index("021_kb_projection.sql"),
        "ke_analytics KB 投影 API + fanout": kb_api_ok,
        "scenario 不进入多 KB 自动投影": kb_scenario_boundary_ok,
        "图边按 KB 过滤（含 factRelation 清理）": kb_edges_ok,
        "v1.5 写库 SQL 不含死字段": write_v15_ok,
        "v1.5 role 归一助手": role_helper_ok,
        "v1.5 代码只读 role（不含 is_primary）": code_v15_ok,
        "mcp_service.service_name 唯一索引": (
            "ux_mcp_service_name" in schema
            and "ux_mcp_service_name" in v15_sql
            and "platform_service_id" not in table_block("mcp_service")),
    }
    return H.report(checks, "analytics 配置/投影")


if __name__ == "__main__":
    sys.exit(main())
