"""工具 schema 单一来源（P2 切片 S8a ✓ 从 `server.py` 机械搬运，**内容逐字未改**）

为什么单独放：schema 是**纯声明数据**（零运行时依赖 ✓），却有 500+ 行；
搬出来后 `server.py` 只留 `def tool_definitions(): return TOOL_SCHEMAS` ✓
"""
from __future__ import annotations

import os
import sys

_CORE = os.path.abspath(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                     "..", "ke-core"))
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)

# schema 里有两处**运行期引用**（枚举清单必须与实现同源 ✓，不能写死字符串 ✗）：
#   · `ke_audit.SCOPES`（audit_scan 的 scope 取值）
#   · `ke_plan`（计划的阶段/动作枚举）
import ke_audit  # noqa: E402
import ke_plan  # noqa: E402

TOOL_SCHEMAS = [
        {
            "name": "ontology_types",
            "description": ("返回某本体模型的可用类与关系（含 domain/range），供核对类型是否合法。"
                            "**可用 `focus` / `classes` / `relations` 收窄**（技能按对话缩范围："
                            "如 focus=\"Service\" 只看服务相关）。返回里 `class_attributes` 给出**每个类允许的"
                            "数据属性**（本体声明，含祖先）—— 落库时 `nodes[].attributes` 与 "
                            "`edges[].properties` 的键就按它填（未声明的键会被回报为 violations，不拦写入）。"),
            "inputSchema": {"type": "object", "properties": {
                "model": {"type": "string", "description": "本体模型 key（bmm / ea / ea-service …）"},
                "focus": {"type": "string",
                          "description": "关键词收窄（匹配类/关系的中文标签或 prefixed，大小写不敏感）"},
                "classes": {"type": "array", "items": {"type": "string"},
                            "description": "显式白名单（prefixed），给了就以它为准"},
                "relations": {"type": "array", "items": {"type": "string"},
                              "description": "显式白名单（prefixed）"},
                "with_attributes": {"type": "boolean",
                                    "description": "是否附带 class_attributes（默认 true）"},
            }, "required": ["model"]},
        },
        {
            "name": "ontology_paths",
            "description": ("枚举两个本体类之间的**类级通路**（≤ max_hops 跳；含正向与反向），"
                            "用于先确认「事实→维度」「活动→任务」等路径，再按路径查实例。"
                            "无通路时返回近似类型建议，不直接报错。"),
            "inputSchema": {"type": "object", "properties": {
                "from_class": {"type": "string", "description": "起点类（prefixed，如 analytics:Fact）"},
                "to_class": {"type": "string", "description": "终点类（prefixed，如 analytics:Dimension）"},
                "max_hops": {"type": "integer", "description": "最大跳数（默认 3）"},
                "limit": {"type": "integer", "description": "最多返回通路数（默认 50）"},
            }, "required": ["from_class", "to_class"]},
        },
        {
            "name": "mapping_lookup",
            "description": ("查询事实/维度的**物理映射**：binding + field_mapping + enum_mapping。"
                            "必须使用知识页的 mapping_object_type / mapping_object_id；"
                            "service_id 用知识页的 mapping_service_id（不是平台 mcp_services.id）。"
                            "事实字段只能映射 fact_table 登记的事实表；维表交给 Dimension。"
                            "status=formula_only 表示公式/直接列维度（用 levels[].formula_sql）；"
                            "missing 表示无可用映射，禁止猜表名。"),
            "inputSchema": {"type": "object", "properties": {
                "mapping_object_type": {"type": "string", "enum": ["fact", "dimension"],
                                        "description": "知识页的 mapping_object_type"},
                "mapping_object_id": {"type": "string",
                                      "description": "知识页的 mapping_object_id（内部 fact_id/dimension_id，不是 slug/标题）"},
                "mapping_service_id": {"type": "string",
                                       "description": "知识页的 mapping_service_id，如 svc_postgresql"},
            }, "required": ["mapping_object_type", "mapping_object_id"],
               "additionalProperties": False},
        },
        {
            "name": "fact_match",
            "description": ("按指标、事实表/事实对象、目的（场景/意图）、筛选条件、"
                            "分组字段、分类统计字段，对 active Fact 做只读相似度排序。"
                            "decision=confident 才自动继续；ambiguous 让用户选择或补充后重算；"
                            "no_match 不得猜事实。工具不返回物理列。"),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "metrics": {"type": "array", "items": {"type": "string"},
                                "description": "指标/计算清单（用户问题中的度量与计算）"},
                    "fact_tables": {"type": "array", "items": {"type": "string"},
                                    "description": "事实表/事实对象清单；可留空"},
                    "filters": {"type": "array", "items": {"type": "string"},
                                "description": "筛选条件关键词"},
                    "group_by": {"type": "array", "items": {"type": "string"},
                                 "description": "分组字段"},
                    "classification_fields": {"type": "array", "items": {"type": "string"},
                                              "description": "分类统计使用的字段/维度"},
                    "intent": {"type": "string",
                               "description": "目的/场景/意图关键词"},
                    "mapping_service_id": {"type": "string",
                                           "description": "可选：只返回该 active 服务下的事实"},
                    "top_k": {"type": "integer", "description": "候选数量，默认 5，最大 20"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "scenario_lookup",
            "description": ("查询标准取数场景的语义、来源事实、事实表↔事实表关联路径（scenario_join）与固定筛选（scenario_filter）。"
                            "必须在本轮 mapping_lookup 全部通过后调用；"
                            "按 mapping_object_id（事实）和 mapping_service_id 返回候选；"
                            "scenario_join 不记录事实↔维表路径；多候选或多 JOIN 路径时要求用户确认。"),
            "inputSchema": {"type": "object", "properties": {
                "scenario_id": {"type": "string", "description": "场景 ID（可选）"},
                "mapping_object_id": {"type": "string",
                                      "description": "事实的 mapping_object_id（如 fact_agent_tool_call）"},
                "mapping_service_id": {"type": "string",
                                       "description": "mapping_service_id，如 svc_postgresql"},
                "intent": {"type": "string", "description": "用户意图关键词，用于候选排序"},
            }, "additionalProperties": False},
        },
        {
            "name": "scenario_save",
            "description": ("标准取数场景**最小保存契约**（本地校验，**不执行 SQL**）：按 name/intent/source_sql "
                            "与现有场景比对（SQL 指纹 + 名称/意图分数），返回 create/update/ambiguous；"
                            "ambiguous 必须传 scenario_id 或让用户确认。只做 SQL 语法与本地配置校验，"
                            "回执 sql_syntax_ok / sql_executed=false / requires_run_select=true / sql_hash；"
                            "**不调用外部 run_select**，不依赖 platform_service_id/name/service_url，"
                            "也不需要外部 service_id；SQL 可执行性由 agent 用场景绑定服务的 run_select 实际执行，"
                            "失败即停。可选 sql_execution 只作执行回执审计并按 sql_hash 匹配（不执行、不据此放行）。"
                            "缺事实/事实表/binding/scenario_fact 时自动补齐（只补最小依赖；未给服务则跳过 "
                            "binding/服务页并给 warning）；只同步 canonical 场景/事实/服务页，SQL 必须出现在场景页正文。"
                            "旧页不删除，只在 cleanup.legacy_slugs 回报，硬删用 audit_purge(slugs=...)。"
                            "dry_run 默认 true；写库要 dry_run=false + confirm=true。"),
            "inputSchema": {"type": "object", "properties": {
                "kb_id": {"type": "string", "description": "目标知识库 UUID"},
                "name": {"type": "string", "description": "场景名称（update 时用于相似度）"},
                "intent": {"type": "string", "description": "场景目的/意图（可为空）"},
                "source_sql": {"type": "string",
                               "description": "单条只读 SELECT/WITH（只做本地语法校验，不执行）"},
                "service_name": {"type": "string",
                                 "description": ("可选：analytics.mcp_service.service_name；不传则跳过 "
                                                 "binding/服务页（不要求平台服务）")},
                "service_id": {"type": "string",
                               "description": ("可选：analytics.mcp_service.service_id（二选一）；"
                                               "不是 run_select 的外部服务 ID")},
                "fact_table": {"type": ["string", "object", "array"],
                               "description": ("可选事实表：'schema.table' 或 "
                                               "{schema,table,table_id,role,grain_keys}（可列表）；"
                                               "不传则按 SQL FROM 推断")},
                "fact_id": {"type": "string", "description": "可选：已有事实 ID"},
                "fact_name": {"type": "string", "description": "可选：新建事实的中文名"},
                "grain": {"type": "string", "description": "可选：事实粒度"},
                "scenario_id": {"type": "string",
                                "description": "可选：显式目标场景 ID（ambiguous 时必须）"},
                "description": {"type": "string", "description": "可选：场景说明"},
                "sql_execution": {"type": "object",
                                  "description": ("可选：agent 已执行的 run_select 回执 "
                                                  "{ok,sql_hash,service_id,row_count,columns,truncated,...}；"
                                                  "只审计并按 sql_hash 与 source_sql 匹配，本工具不执行；"
                                                  "hash 不一致按未执行处理，不阻断保存")},
                "dry_run": {"type": "boolean",
                            "description": "默认 true：只做本地校验 + 预览，不写库"},
                "confirm": {"type": "boolean",
                            "description": "写库必须 true：用户已确认预览"},
                "session_no": {"type": "string", "description": "可选：会话编号（库范围校验用）"},
            }, "required": ["kb_id", "name", "source_sql"],
               "additionalProperties": False},
        },
        {
            "name": "scenario_semantic_validate",
            "description": ("标准取数场景 → 语义层的**只读前置校验**：场景 active、绑定的 MCP 服务 active、"
                            "SQL 可解析。**不执行 SQL**（返回 sql_executed=false/requires_run_select=true）；"
                            "必须由 agent 用 WeKnora 注册的 MCP 工具名实际调用 run_select(sql=...)，"
                            "不传 analytics service_id；失败即停。"
                            "缺失 binding 不再阻断：返回 `binding_actions[].action=create`，"
                            "由 plan/apply 补齐。`scenario_id` 单场景与 `scenario_ids` 批量二选一；"
                            "`fact_table` / `dimension_tables` 可覆盖表角色。"),
            "inputSchema": {"type": "object", "properties": {
                "scenario_id": {"type": "string", "description": "标准取数场景 ID（单场景）"},
                "scenario_ids": {
                    "type": "array", "items": {"type": "string"},
                    "description": "批量场景 ID；与 scenario_id 二选一，批量时一次 plan/apply"},
                "mapping_service_id": {"type": "string",
                                       "description": "可选：必须与场景绑定服务一致"},
                "fact_table": {
                    "type": ["string", "array", "object"],
                    "description": ("事实表角色覆盖：schema.table 或 "
                                    "[{schema,table,role,grain_keys}]；"
                                    "不传则按 SQL FROM/JOIN 与已登记表推断")},
                "dimension_tables": {
                    "type": ["string", "array", "object"],
                    "description": ("维度表角色覆盖：schema.table 或 [{schema,table,role}]；"
                                    "不传则按 SQL JOIN 与已登记表推断")},
            }, "anyOf": [{"required": ["scenario_id"]}, {"required": ["scenario_ids"]}],
               "additionalProperties": False},
        },
        {
            "name": "scenario_semantic_plan",
            "description": ("标准取数场景 → 语义层的**只读差异计划**：扫描场景 SQL 的表/列/聚合/过滤/分组，"
                            "和现有 Fact 的基础指标、派生指标、非指标字段、维度链接、物理映射比对，"
                            "列出 missing、blocking questions 与 suggestions。questions 带稳定 id/options，"
                            "只能用 decisions 按 option 回答；缺中文名/枚举/fact_bootstrap 属 suggestions，"
                            "用 SQL alias/列名/物理值兜底，不阻断。支持 `scenario_ids` 批量："
                            "合并分析、只出一个 plan_id、一次 apply。返回 plan_decisions/plan_supplements/"
                            "plan_inputs、decisions_digest/supplements_digest；plan_id 是有效写计划指纹，"
                            "不是输入哈希。旧场景 sql_semantics.answers 不再读取。"
                            "field_scope=fact_table 时 described_tables 必填（describe_table 原始结果），"
                            "无 comment 字段只生成非阻断 field_comment question；"
                            "SELECT 中 sum/avg/min/max 的参数列（含派生表达式聚合）首次判定 measure；"
                            "已有 descriptive 字段需 fact_field_role decisions 确认；"
                            "本工具不写库、不执行 SQL。"),
            "inputSchema": {"type": "object", "properties": {
                "scenario_id": {"type": "string", "description": "标准取数场景 ID（单场景）"},
                "scenario_ids": {
                    "type": "array", "items": {"type": "string"},
                    "description": "批量场景 ID；与 scenario_id 二选一，批量时一次 plan/apply"},
                "fact_id": {"type": "string",
                            "description": "可选：目标事实 ID；不传则按来源事实/事实表自动判定"},
                "answers": {"type": "object",
                            "description": ("兼容入口（deprecated）：等价于 supplements；"
                                            "新调用请用 decisions/supplements。只补 SQL 提不出的语义，"
                                            "不传 tables；缺失中文名/枚举不阻断。")},
                "decisions": {"type": "object",
                              "description": ("按 question.id 回答确定性分支："
                                              "{qid:{option:'select:<fact_id>'|'create'|'reject'|"
                                              "'keep_existing'|'ignore', reason?}}；"
                                              "只能选 questions[].options；不接受 actions。")},
                "supplements": {"type": "object",
                                "description": ("可选语义补充（不是 question 回答）："
                                                "labels/enums/metrics/fields/by_scenario/aliases；"
                                                "labels 只放主名称字符串；已有对象同义词用 aliases/synonyms；"
                                                "优先 field_comments/metadata，缺中文名/枚举不阻断。")},
                "source_sql": {"type": "string",
                                "description": ("无场景直接提取模式：用户已成功执行的单条 SELECT；"
                                                "与 scenario_id/scenario_ids 二选一；不写场景/场景页。")},
                "service_name": {"type": "string",
                                  "description": "source_sql 模式可选：WeKnora 注册的 MCP 服务名（仅用于本地映射，不是外部工具参数）"},
                "mapping_service_id": {"type": "string",
                                       "description": "可选：必须与场景绑定服务一致"},
                "fact_table": {
                    "type": ["string", "array", "object"],
                    "description": ("事实表角色覆盖：schema.table 或 "
                                    "[{schema,table,role,grain_keys}]；"
                                    "不传则按 SQL FROM/JOIN 与已登记表推断")},
                "dimension_tables": {
                    "type": ["string", "array", "object"],
                    "description": ("维度表角色覆盖：schema.table 或 [{schema,table,role}]；"
                                    "不传则按 SQL JOIN 与已登记表推断")},
                "field_scope": {
                    "type": "string", "enum": ["sql", "fact_table"],
                    "description": ("字段范围。sql=仅场景 SQL 使用字段（默认）；"
                                    "fact_table=用场景绑定 MCP 的 describe_table 返回列扩展事实字段，"
                                    "仅补有 comment 的列，且不自动增删改已有 fact_field。")},
                "described_tables": {
                    "type": "array",
                    "description": ("field_scope=fact_table 时必填：场景绑定 MCP 的 describe_table 结果；"
                                    "每项 {schema,table,columns:[{name,data_type,comment,is_nullable}]}。"
                                    "comment 为空且用户未提供 field_comments 时不新增 fact_field。"),
                    "items": {"type": "object"}},
            }, "anyOf": [{"required": ["scenario_id"]}, {"required": ["scenario_ids"]},
                         {"required": ["source_sql"]}],
               "additionalProperties": False},
        },
        {
            "name": "scenario_semantic_apply",
            "description": ("标准取数场景 → 语义层的**唯一写入口**：把 plan 的差异写入 analytics 配置表，"
                            "再同步事实/维度/场景页与语义关系。必须同时满足 `confirm=true`、"
                            "`plan_id` 与当前有效计划一致、`dry_run=false`；只阻断事实选择/建事实/"
                            "指标口径冲突等 blocking questions；缺中文名/枚举属 suggestions，"
                            "可用 SQL alias/物理值兜底，不拒绝写入。"
                            "`dry_run=true` 只预览、不需要 confirm；真正写库才要求 confirm=true,dry_run=false。"
                            "`scenario_ids` 批量时一次事务写全部动作、用同一个 plan_id。"
                            "decisions/supplements/field_scope/described_tables 应与 plan 相同；"
                            "不接受 agent 提供的 actions。"
                            "事实字段只映射 fact_table 登记的事实表；维表交给 Dimension；"
                            "写入后返回 mapping_lookup 与 scenario_lookup 的复核结果。"),
            "inputSchema": {"type": "object", "properties": {
                "scenario_id": {"type": "string", "description": "标准取数场景 ID（单场景）"},
                "scenario_ids": {
                    "type": "array", "items": {"type": "string"},
                    "description": "批量场景 ID；与 scenario_id 二选一，批量时一次 plan/apply"},
                "kb_id": {"type": "string",
                          "description": ("可选：本次提取绑定/登记的知识库 UUID；省略时按 "
                                          "analytics.kb_projection 自动 fanout 到已关联 KB；"
                                          "scenario 只同步显式 kb_id，不进入多 KB 自动投影")},
                "fact_id": {"type": "string", "description": "可选：目标事实 ID"},
                "answers": {"type": "object",
                            "description": "兼容入口（deprecated，等价 supplements）；不要传 tables"},
                "decisions": {"type": "object",
                              "description": "与 plan 相同的 decisions（可直接回传 plan_decisions）；只选 option，不接受 actions"},
                "supplements": {"type": "object",
                                "description": "与 plan 相同的可选语义补充（可直接回传 plan_supplements）"},
                "plan_id": {"type": "string",
                            "description": "同一次 scenario_semantic_plan 返回的有效写计划指纹；SQL/事实/动作变化会失效"},
                "confirm": {"type": "boolean",
                            "description": "必须为 true：用户已确认 diff"},
                "dry_run": {"type": "boolean",
                            "description": "默认 true：只回待写动作，不写库"},
                "mapping_service_id": {"type": "string",
                                       "description": "可选：必须与场景绑定服务一致"},
                "session_no": {"type": "string",
                               "description": "可选：会话编号（库范围校验用）"},
                "fact_table": {
                    "type": ["string", "array", "object"],
                    "description": ("事实表角色覆盖：schema.table 或 "
                                    "[{schema,table,role,grain_keys}]；"
                                    "不传则按 SQL FROM/JOIN 与已登记表推断")},
                "dimension_tables": {
                    "type": ["string", "array", "object"],
                    "description": ("维度表角色覆盖：schema.table 或 [{schema,table,role}]；"
                                    "不传则按 SQL JOIN 与已登记表推断")},
                "field_scope": {
                    "type": "string", "enum": ["sql", "fact_table"],
                    "description": "与 plan 相同；apply 会按同一字段范围重算，保证 plan_id 一致"},
                "described_tables": {
                    "type": "array",
                    "description": "与 plan 相同的 describe_table 结果；不改则计划指纹会变化",
                    "items": {"type": "object"}},
                "source_sql": {"type": "string",
                                "description": "与 plan 相同的无场景直接提取 SQL；不写 scenario/scenario_fact"},
                "service_name": {"type": "string",
                                  "description": "与 plan 相同的本地 MCP 服务名（不是外部工具参数）"},
                "save_scenario": {"type": "boolean",
                                  "description": "source_sql 模式可选：语义写入后同时保存场景；需要 kb_id"},
                "scenario_name": {"type": "string",
                                  "description": "source_sql 同时保存场景时的场景名称"},
                "scenario_intent": {"type": "string",
                                     "description": "source_sql 同时保存场景时的意图说明"},
            }, "required": ["plan_id"],
               "anyOf": [{"required": ["scenario_id"]}, {"required": ["scenario_ids"]},
                         {"required": ["source_sql"]}],
               "additionalProperties": False},
        },
        {
            "name": "skills",
            "description": ("**技能目录 / 技能指令**（本服务的技能库在 `skills/<id>/SKILL.md`，单一来源）。"
                            "不传 `skill` → 返回目录（id / name / when / models / stages / tools）；"
                            "传 `skill` → 返回该技能**完整指令**，并附带它需要的**本体面**"
                            "（按技能声明的 scope 收窄好的类 / 关系 / 每个类的数据属性）。"
                            "用法：先看目录判断用哪个技能，再取全文照做 —— **不要凭记忆猜步骤**。"),
            "inputSchema": {"type": "object", "properties": {
                "skill": {"type": "string",
                          "description": "技能 id（如 domain_modeling / knowledge_extract / "
                                         "report_compose …）；留空 = 只看目录"},
                "model": {"type": "string",
                          "description": "可选：本次想用的本体模型（覆盖技能默认值，如 bmm）"},
            }},
        },
        {
            "name": "job_status",
            "description": ("查询**异步任务回执**（当前用于 `service_overview(apply=true)` 的总览页刷新，"
                            "渲染 12 个服务约 1-3 分钟）。不传 `job_id` → 列出最近任务概览。"
                            "整篇抽取工具已于 2026-09-22 退役：建模改用 `domain_modeling` 技能的分批"
                            "流程（`doc_outline` → `save_knowledge(stage=\"graph\", session={...})` "
                            "→ `extract_state`）。"),
            "inputSchema": {"type": "object", "properties": {
                "job_id": {"type": "string", "description": "异步受理回执里的 job_id（留空 = 列出最近任务）"},
            }},
        },
        {
            "name": "kb_export",
            "description": ("**运维 · 导出知识库**：把指定知识库导出成文件（PG 页/目录/版本快照 + Neo4j 节点/边），"
                            "落在服务端 `exports/` 并打成 zip；回执给 **download** 链接（下载到本地）。"
                            "用于**本机 → 内网**迁移、建测试库、离线留档。"),
            "inputSchema": {"type": "object",
                            "properties": {"kb_id": {"type": "string"},
                                           "out_dir": {"type": "string", "description": "可选：导出目录（默认 exports/kb-<id前8位>-时间戳）"},
                                           "make_zip": {"type": "boolean", "description": "默认 true 打 zip"}},
                            "required": ["kb_id"]},
        },
        {
            "name": "audit_scan",
            "description": ("知识运维**只读体检**：比对 wiki ↔ 本体图谱 ↔ 本体模型，并找出异常数据。"
                            "检查项：悬空出边(A1)、in_links 不一致(A2)、类型/元数据矛盾(A3/A6)、"
                            "重复或自环关系行(A5)、类型不在模型(B1)、关系不在模型(B2)、"
                            "range 违反(B3)、模型库页与投影不一致(B4)、"
                            "**无来源文档的实例页(C1)**、**来源文档已删/不存在(C2)**、"
                            "同语义多页(D1)、软删残留(D2)、孤儿快照(D3)、"
                            "**近似重复知识(S1，3-gram 相似度)**、**领域上下文之外的同名页(S2)**、"
                            "**模板章节完整性(T1：文档类页缺模板必填章节 medium；"
                            "T2：模板页解析不出章节表/未声明 applicableReportType low)**、"
                            "**报告快照落后外部台账(G4：引用块 `rev` < 台账当前 `rev` low；"
                            "台账/绑定不可读也从实报)**。"
                            "**建议每次 `save_knowledge` 落库后跑一次**（`scope=all` 已含 S1/S2）："
                            "落库已**不做相似度合并**，相似知识的裁决统一在巡检做（并入/补别名/跨库映射）。"
                            "返回 summary/totals/findings（每条含 severity、subject、detail、fix_hint）。"
                            "**本工具不写任何数据**；清理需另行确认（P2）。"),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "kb_id": {"type": "string", "description": "知识库 UUID（单库巡检）"},
                    "kb_ids": {"type": "array", "items": {"type": "string"},
                               "description": "多库巡检：会话绑定的库 id 清单（每库一份独立报告）"},
                    "scope": {"type": "string", "enum": list(ke_audit.SCOPES),
                              "description": "all(默认) / wiki(A) / model(B) / source(C) / dupes(D) / "
                                             "similar(S1/S2) / template(T1/T2 模板章节完整性) / "
                                             "ext(G4 快照落后台账 + G5 模板·契约·正文三方一致) / "
                                             "taskio(任务 activityEntry/Exit 的 dataobject/text/ontology/rules 语法与引用)"},
                    "stage": {"type": "string", "enum": ["draft", "handoff"],
                              "description": "`scope=taskio` 用：draft 只报不阻断；handoff 的 high 项为 blocking（默认）"},
                    "max_findings": {"type": "integer",
                                     "description": "最多返回多少条明细，默认 50（计数始终完整）"},
                    "template_kb_id": {"type": "string",
                                       "description": "`scope=template` 时模板页所在库（名称或 UUID）"
                                                      "——**模板以领域库为准**：报告在任务库、"
                                                      "模板在领域库 ⇒ 显式指定领域库；"
                                                      "空则只看本库（不跨库乱扫 ✗）"},
                },
                "required": ["kb_id"],
            },
        },
        {
            "name": "audit_plan",
            "description": ("生成**只读**的清理/修复计划（**不写任何数据**）：列出要删/要改的清单与理由，"
                            "并给出 plan_id 与执行命令。kinds：`init`（初始化＝清空该 KB 的 wiki 与图谱）、"
                            "`all`（清理异常+修一致性问题：悬空关系行、in_links、重复关系行、无来源页、"
                            "来源已删页、软删残留、孤儿快照）、或具体 kind。"
                            "**执行必须由人工确认后走 CLI/HTTP（apply --confirm）** —— 本工具绝不执行。"),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "kb_id": {"type": "string", "description": "知识库 UUID"},
                    "kinds": {"type": "string",
                              "description": "init / all / 逗号分隔的具体 kind（默认 all）"},
                    "scope": {"type": "string", "enum": list(ke_audit.SCOPES),
                              "description": "顺带带出的现状快照范围，默认 all"},
                },
                "required": ["kb_id"],
            },
        },
        {
            "name": "save_knowledge",
            "description": ("**设计落库（不调用大模型）**：把概要设计内容写成 wiki 页与本体图谱。两段式："
                            "`stage=report` 先落**概要设计报告 md**（整篇写成索引页/父页）；"
                            "`stage=graph` 再把报告**细分**出的节点/关系落成各自 wiki 页 + 本体关系"
                            "（每个 IT 服务/应用系统一页，挂在报告页下）。"
                            "**落库必须显式 `mode=\"apply\"`**（默认 dry_run 只算不写，回执 `applied=false`）。"
                            "再跑同一份内容 = **更新同一页**（报告页按标题/上游自动复用 slug，正文整体替换；"
                            "节点页 slug 命中原页即合并，不会重复建页）。"
                            "页面 slug 规则：`<类型所属模块>/<类小写>/<名称>`，故 MCP 服务页在 "
                            "`ea/mcpservice/<名称>`（历史模块 `bmm-ea-ext/…` 已废弃，按旧前缀检索必然 0 结果）。"
                            "落库与抽取路径**共用同一份实现**：相似度两阈值（高→合并现有页、低→新增页、"
                            "中间→生成「待确认合并」页交人工裁决）、版本快照、溯源、目录重建都一致；"
                            "**每次写页都会重算该页出边并重建全库 `in_links`**，所以关系面板/入边即时可见。"
                            "合规校验：类必须在本体里、关系必须满足 domain/range，违规进 violations 不入库。"
                            "**新建「应用/系统」节点必须人工确认**：默认 dry_run 只给清单，"
                            "确认后 mode=apply 且带 confirmed_new_applications 重跑（幂等，同标题只更新）。"),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "kb_id": {"type": "string", "description": "目标知识库 UUID 或精确库名（**写库前必须唯一确定**）"},
                    "kb_ids": {"type": "array", "items": {"type": "string"},
                               "description": ("会话里绑定的知识库 id 清单（`<bound_knowledge_bases>` 原样传）。"
                                               "**写操作**：>1 个且未传 kb_id 会被拒（要求用户指明）；"
                                               "恰好 1 个时等价于显式指定。**读操作**：多库一起查")},
                    "confirm_kb_match": {"type": "boolean",
                                        "description": ("模糊匹配（uuid 前缀 / 名称包含）命中唯一库时的**二次确认**："
                                                        "true 才允许写；精确匹配（完整 uuid / 精确库名）不需要")},
                    "session_no": {
                        "type": "string",
                        "description": ("**本会话编号**（WeKnora 会话 id，uuid 形态）。**落库（apply）必传**："
                                        "服务端拿它去 `sessions` 表取「**会话选择的智能体**」"
                                        "（`agent_config.agent_id` → `custom_agents.name`）作为 `agentName`、"
                                        "取租户名作为 `tenantName`，并给本次**所有**页自动挂 `bmm:sourceSession`。"
                                        "**取不到会话身份 → 拒绝写库**（回执 `need_session=true` + `reason`）——"
                                        "会话编号不由你编造，必须是运行时给你的编号（或写在会话页属性 `bmm:sessionNo`）。")},
                    "context": {"type": "string",
                                "description": ("本技能上下文（**可选，自由字符串**）：如 `domain_modeling` / "
                                                "`rule_engineering` / `process_modeling`；未登记的值按默认文案渲染"
                                                "（**不再做枚举校验** ✗ 旧的 ea_* 枚举已下线）。")},
                    "projection_write": {
                        "type": "boolean",
                        "description": ("默认 false：analytics 的 Fact/Dimension/StandardQueryScenario "
                                        "是配置投影页，save_knowledge 直接写会被拒（violation=projection_only）；"
                                        "只有明确要手工覆盖投影页时才传 true。")},
                    "stage": {"type": "string", "enum": ["report", "graph"],
                              "description": "report=先落报告页（返回 slug）；graph=再落细分节点与关系"},
                    "relations_only": {
                        "type": "boolean",
                        "description": ("**纯关系模式**（2026-10-30）：`stage=graph` 时**只补边、不写页、不动版本**。"
                                        "用于「报告/评测页先单独建（stage=report）→ 再补它与对象/规则的关系」；"
                                        "此时 `edges` 的 source/target 只要求**页已存在**（不必在本次 nodes 里）。"
                                        "`violations`（domain/range 不匹配、属性无 domain）**只回报不阻断**；"
                                        "`BODHI_STRICT_RELATIONS=1` 时改为拦截。`mode=dry_run` 只校验不写。")},
                    "model": {"type": "string", "description": "本体模块 key：`bmm`（默认，BMM/EA 业务本体）或 `agent`（智能体开发本体：技能/工具/MCP/评估）；`ea` 已退役（模块已删，传它会报错）"},
                    "report": {
                        "type": "object",
                        "description": ("报告页与溯源信息：{title, content_md(报告全文), slug(可选，"
                                        "graph 段要用它挂父页), upstream(上游页 slug 数组), "
                                        "source_document_id(需求文档 id，方案 C 溯源), "
                                        "source_document_title, source_kind(source_kind 见 TextualDataObject), "
                                        "source_locator(统一来源定位，语法见 bpmn:TextualDataObject), "
                                        "source_text_slug(可选，TextualDataObject 页 slug), page_type(默认 summary)}"),
                        "properties": {"title": {"type": "string"}, "content_md": {"type": "string"},
                                       "slug": {"type": "string"},
                                       "upstream": {"type": "array", "items": {"type": "string"}},
                                       "source_document_id": {"type": "string"},
                                       "source_document_title": {"type": "string"},
                                       "source_kind": {"type": "string",
                                                       "enum": ["external_doc", "kb_document",
                                                                "session_attachment", "session_text",
                                                                "wiki_page", "file"]},
                                       "source_locator": {"type": "string",
                                                         "description": "ext-doc/kb/session/page/file locator；ext-doc 必须带 object+key"},
                                       "source_text_slug": {"type": "string"}},
                    },
                    "nodes": {
                        "type": "array",
                        "description": ("细分节点：[{name, type(本体类，如 ea:Service / ea:APIService / "
                                        "ea:MCPService / ea:SkillService / bmm:SubSystem / bmm:MainSystem), "
                                        "purpose(用途), inputs[], outputs[], "
                                        "assertions[{id,kind:'N|E',assertion}], attributes{数据属性:值}, "
                                        "definition, description?, aliases?, retag?}]；"
                                        "**`attributes` 的键 = 本体为该类（或祖先）声明的数据属性**"
                                        "（见 `ontology_types(model).class_attributes`；未声明的键会被回报为 "
                                        "violations(kind=attribute)，不拦写入，但要长期用就补本体）。"
                                        "服务页会自动渲染 用途/输入输出/设计规范(ASSERTION)/属性/被引用(入边)。"
                                        "**类型变更（如 API 服务→MCP 服务）用 `retag: true`**：命中同根类的既有页时"
                                        "合并并改类型，不会新建第二份"),
                        "items": {"type": "object"},
                    },
                    "edges": {
                        "type": "array",
                        "description": ("关系：[{source, type(本体对象属性，如 ea:applicationProvidesService / "
                                        "ea:stepUsesService / easvc:operationOperatesOnAttribute), target, "
                                        "label?, properties?(边限定属性，键 = **源类**声明的数据属性)}]；"
                                        "`properties` 会渲染成页面里独立的 `## 关系限定（边属性）` 小节"
                                        "（不改 `## 本体关系` 的行语法，反向边/审计不受影响）；"
                                        "**改设计要减边时给 `retract: true`**（撤回该关系：删掉源页里指向 "
                                        "target 的那一行 + 同键的关系限定行，回执列在 `retract`）；"
                                        "target 可以是本次节点名，也可以是库内已有页标题（会解析成 slug）"),
                        "items": {"type": "object"},
                    },
                    "mode": {"type": "string", "enum": ["dry_run", "apply"],
                             "description": ("**默认 dry_run = 只算不写库**（回执里 `applied=false`、"
                                             "`dry_run=true`、`write_note` 会提示）。**要真正落库必须显式传 "
                                             "`apply`**；写完用回执 `page_versions`（含 before 版本）或巡检复核。")},
                    "confirmed_new_applications": {
                        "type": "array", "items": {"type": "string"},
                        "description": "**人工已确认**可新建的「应用/系统」节点名称清单",
                    },
                    "session": {
                        "type": "object",
                        "description": ("**领域建模 v2 的分批会话**（可选；只在按批次建模时传）："
                                        "{knowledge_id(本篇文档), round_no(第几轮), budget_tokens(本轮 token 上限),"
                                        " cursor(本批起始单元), next_cursor(回执里 doc_outline 给的下一批游标),"
                                        " doc_title}。带上它时：回执会给每个**新建页**编会话编号 "
                                        "`created[].no`，并把页面索引/轮次/游标写进会话状态（`extract_state` 可查）。"
                                        "dry_run 只预览编号，不落状态。"),
                        "properties": {"knowledge_id": {"type": "string"}, "round_no": {"type": "integer"},
                                       "budget_tokens": {"type": "integer"}, "cursor": {"type": "integer"},
                                       "next_cursor": {"type": "integer"}, "doc_title": {"type": "string"}},
                    },
                },
                "required": ["kb_id", "stage"],
            },
        },
        {
            "name": "import_probe",
            "description": ("**结构化批量建模·探表（只读）**：读 Excel/CSV 的**结构**——sheet 名、表头、行数、抽样 3 行、"
                            "**重复表头**、**列前缀**（判断一张表里有几个实体）、疑似主键列。"
                            "用法：先 `import_probe(file=…, sheet=…)`，和用户对齐「哪些列是哪个类/属性/外键」后，"
                            "再逐个目标 `import_plan` → `import_apply`。零依赖（xlsx 走标准库 zip+xml）。"),
            "inputSchema": {"type": "object", "properties": {
                "file": {"type": "string", "description": "文件路径（宿主机可读路径）"},
                "sheet": {"type": "string", "description": "可选：只探某个 sheet"},
                "sample": {"type": "integer", "description": "抽样行数（默认 3）"}},
                "required": ["file"]},
        },
        {
            "name": "import_plan",
            "description": ("**结构化批量建模·计划（只读）**：**一次只处理一个类（含其数据属性）或一条关系**。"
                            "`kind=class` 给 `target`（本体类）+ `key_column`（行→slug 的键列）+ `mapping`（列→数据属性）；"
                            "`kind=relation` 给 `target`（本体关系）+ `source_key_column`/`target_key_column` + "
                            "`source_class`/`target_class`。回执给影响面（create/update/duplicate_keys/empty_keys/dangling）、"
                            "页样例、待确认问题与 `ticket`。工具**只做确定性校验**（类/属性是否已声明、键唯一、外键命中），"
                            "语义由你（智能体）从用户描述得出。"),
            "inputSchema": {"type": "object", "properties": {
                "kind": {"type": "string", "enum": ["class", "relation"]},
                "target": {"type": "string", "description": "类（bmm:MainSystem）或关系（bmm:mainSystemContainsSubSystem）"},
                "file": {"type": "string"},
                "kb_id": {"type": "string", "description": "目标知识库（uuid 或精确库名）"},
                "sheet": {"type": "string"},
                "key_column": {"type": "string"},
                "mapping": {"type": "object", "description": "列名 → 数据属性（systemNo 或 bmm:systemNo）"},
                "title": {"type": "string", "description": "标题模板，如 {主系统英文名称}（{主系统系统编号}）"},
                "aliases": {"type": "array", "items": {"type": "string"}},
                "source_key_column": {"type": "string"},
                "target_key_column": {"type": "string"},
                "source_class": {"type": "string"},
                "target_class": {"type": "string"},
                "unknown_to_description": {"type": "boolean", "description": "未映射列是否聚合进 description（默认 true；部门这类实体建议 false）"},
                "enums": {"type": "object", "description": "枚举列 → 关系（不是数据属性）：{\"级别\":{\"relation\":\"bmm:hasEnforcementLevel\",\"values\":{\"强制\":\"bmm:Strict\",\"推荐\":\"bmm:Advisory\"}}}；工具只校验关系对该类是否合法，取值映射由技能从用户口径给"},
                "prune": {"type": "boolean", "description": "重跑时软删本批多出来的页"},
                "batch_id": {"type": "string", "description": "同一份文件多次目标共用一个 batch（便于 import_state 收敛）"},
                "limit": {"type": "integer"}},
                "required": ["kind", "target", "file", "kb_id", "key_column"]},
        },
        {
            "name": "import_apply",
            "description": ("**结构化批量建模·执行（写）**：按 `import_plan` 给的 `ticket` 落库，**只写那一个目标**；"
                            "内部按 500 行/事务分批；幂等（内容没变的页**零写入**，变化走快照 + version+1）；"
                            "关系批次把关系行写进 **domain 侧页**的「## 本体关系」（关系走 Neo4j 图，出入链已废弃）。"
                            "写权限：对该库有写权限（属主 / kb_shares 的 editor|writer|admin）。"),
            "inputSchema": {"type": "object", "properties": {
                "ticket": {"type": "string"},
                "actor": {"type": "string"},
                "prune": {"type": "boolean"}},
                "required": ["ticket"]},
        },
        {
            "name": "migrate_article_body",
            "description": ("**维护·正文主键迁移（写，默认 dry_run）**：正文事实源是**图节点 `articleBody`**"
                            "（旧键 `wiki_content` 仅作兼容别名），PG `wiki_pages.content` 是渲染缓存。"
                            "本工具 ① 把图里只有 `wiki_content` 的节点回填 `articleBody`（**幂等**）；"
                            "② 清掉 `page_metadata.ontology.attributes` 里残留的 `wikiContent` 键"
                            "（属性里再存正文只会漂移 ✗）。`dry_run=true`（默认）只报影响面。"),
            "inputSchema": {"type": "object", "properties": {
                "kb_id": {"type": "string", "description": "空 = 全库"},
                "dry_run": {"type": "boolean", "description": "默认 true：只统计，不写"}},
            },
        },
        {
            "name": "clean_alias_noise",
            "description": ("**维护·清别名噪音（写，默认 dry_run）**：删掉页面 `aliases` 里**与标题同名**的标签"
                            "（历史写入把标题也塞进了 aliases ⇒ 巡检 W7 报低风险噪音）。"
                            "只删**完全相同**的项，真别名（缩写/英文名）一律保留 ✓；"
                            "执行时**先写 `wiki_page_revisions` 快照**再改，`version+1`（可回退）。"
                            "`dry_run=true`（默认）只念清单。"),
            "inputSchema": {"type": "object", "properties": {
                "kb_id": {"type": "string", "description": "空 = 全库（建议先单库 dry-run）"},
                "dry_run": {"type": "boolean", "description": "默认 true：只统计，不写"},
                "limit": {"type": "integer", "description": "最多扫描多少页（默认 2000）"}},
            },
        },
        {
            "name": "audit_purge",
            "description": ("**巡检清理·一步硬删（写，**单库**）**：只要调用者对该知识库**有写权限**就执行，"
                            "不需要后台 plan/confirm。两种用法：① 给 `slugs` → 只硬删这些页（含快照/关系行清理）；"
                            "② 不给 → 按 `kinds` 生成计划并立即执行：`all`（= pages/rows/edges/graph，**不含 init**）"
                            "／`pages`（无来源页 / 来源已删页 / 多源页摘引用）／`rows`（软删旧行 / 孤儿版本快照）"
                            "／`edges`（悬空 / 自环 / 重复关系行）／`graph`（**节点级比对**：该库图上 slug "
                            "不在该库活页里的节点 = 孤儿，含页已软删/从未建过）"
                            "／`init`（清空**该库** wiki+图，保留 `index`；**必须显式**）。"
                            "**所有 kind 只作用于传入的 `kb_id`**：跨库动作（全库软删残留 `deleted_kb_residue`）**已取消**，"
                            "清理软删库请用 `kinds=init, kb_id=<该库>`。"
                            "`dry_run=true` 只看影响面。**删除不可逆**，删前先 `audit_scan` 把 target 念给用户确认。"),
            "inputSchema": {"type": "object", "properties": {
                "kb_id": {"type": "string"},
                "kinds": {"type": "string",
                          "description": ("all（默认，单库清理 pages/rows/edges/graph）或逗号分隔的具体 kind"
                                          "（pages/rows/edges/graph/init）")},
                "slugs": {"type": "array", "items": {"type": "string"}},
                "dry_run": {"type": "boolean"}},
                "required": ["kb_id"]},
        },
        {
            "name": "rules_resolve",

            "description": ("**兼容入口（智能体请统一用 `knowledge_lookup(mode=\"rules\", spec=…)`）**："
                            "**按步骤解析规则（只读；与 `knowledge_lookup(mode=\"rules\")` 同一实现）**："
                            "`direct:<slug>[,<slug>…]` 直接指定；`policy:<策略名/slug片段>` 经策略**递归解析**"
                            "（`includesBusinessPolicy` 出边，支持策略包含策略；规则边**双向**取："
                            "规则→策略 `isDerivedFrom` + 策略→规则 `isBasisFor`）；"
                            "`influencer:<影响因素名/slug片段>` **链路口径**（影响因素→影响手段→策略→规则，"
                            "回执另带 `chain` 明细）；`ask` **只回可选范围**（策略清单、不含规则）由用户定；"
                            "`task:<任务>` **已废弃** ✗（任务边 `bpmn:taskExecutesRule` 已删除）；`path:` 预留。"
                            "回执统一：`resolved_by` + `rules[…]`（含 `needs_extract` / `required_fields` / "
                            "`source` / `strategies`）+ `hash`（可断言）。"
                            "⚠️ 智能体侧请统一用 `knowledge_lookup(mode=\"rules\", spec=…)`（同一实现 + 遥测），"
                            "本工具保留为兼容入口。"),
            "inputSchema": {"type": "object", "properties": {
                "kb_id": {"type": "string", "description": "领域库（规则/策略/任务都在这里）"},
                "spec": {"type": "string",
                         "description": "direct:<slug,…> | policy:<策略> | influencer:<影响因素> | ask | task:<任务> | path:…"},
                "limit": {"type": "integer"}},
                "required": ["kb_id", "spec"]},
        },
        {
            "name": "ke_rule_check",
            "description": ("**规则体检（门禁一，只读）**：字段齐 / 实现方式受控 / 抽取型必填项齐 / "
                            "枚举与台账一致 / 可回溯。回执 `errors[]`（硬错，阻断）+ `warns[]`（分级提醒，"
                            "如「未声明 applies_when」「含模糊词无可量化判据」「参考规范为空」）+ `md`（体检报告）。"
                            "**规则化/规则发布任务页指定的就是本工具**；若不可用，可用 "
                            "`ke_rule_publish(apply=false)` 的 `warns/check_errors` 等价替代并自报 `tool_deviation`。"),
            "inputSchema": {"type": "object", "properties": {
                "kb_id": {"type": "string", "description": "领域库（规则/策略都在这里）"},
                "spec": {"type": "string",
                         "description": "`policy:<策略 slug>`（推荐）| `direct:<规则 slug,…>`；默认取 env BODHI_DEFAULT_RULE_SPEC（未配则必填）"}},
                "required": ["kb_id"]},
        },
        {
            "name": "ke_rule_publish",
            "description": ("**规则发布（双门禁）**：体检 + 回放评测都通过才写 `bmm:ruleHash`；"
                            "`apply=false`（默认）只算不写。回执含 `warns[]`（分级提醒）、`check_errors[]`、"
                            "`gate`（ok/blocked）、`hash_before/hash_after/changed`、`rules[]`（每条 ruleHash）。"),
            "inputSchema": {"type": "object", "properties": {
                "kb_id": {"type": "string", "description": "领域库"},
                "spec": {"type": "string", "description": "`policy:<策略 slug>`（推荐）"},
                "apply": {"type": "boolean", "description": "true=真写 `bmm:ruleHash`；默认 false（dry_run）"}},
                "required": ["kb_id"]},
        },
        {
            "name": "extract_candidates",
            "description": ("**候选抽取（只定位，不判定）**：按 `ke_plan` 的必需事实，从**源文档**（WeKnora `chunks` "
                            "直读 ✓）里定位**逐字行 + 章节位置**，返回 `candidates[]`（每项 `{line, locator}` ✓）。"
                            "⚠️ 返回的 `status` **一律 `unknown`** ✗ —— 判读是你的工作（见技能 `knowledge_extract`）："
                            "文档里有 ⇒ `present` ✓；文档没有但其他库/系统有 ⇒ `absent_verified`（文档遗漏 ✓ 是问题 ✓）；"
                            "哪都没有 ⇒ `unavailable` ✓。**不得**把章节标题命中当成事实命中 ✗（假断言 ✗）。"),
            "inputSchema": {"type": "object", "properties": {
                "kb_id": {"type": "string", "description": "源文档所在库（任务知识库）"},
                "knowledge_id": {"type": "string", "description": "文档 UUID / 标题 / 文件名（如 <标题>.docx）"},
                "domain_kb": {"type": "string", "description": "规则所在库（领域模型）"},
                "task": {"type": "string", "description": "任务（可空）"},
                "other_kbs": {"type": "array", "description": "文档缺时查哪些库（可选）"},
                "turn_id": {"type": "string",
                            "description": "A/B 轮次编号（可选，仅用于判\"本轮首个检索动作\"）"},
                "limit_items": {"type": "integer"}},
                "required": ["kb_id", "knowledge_id"]},
        },
        {
            "name": "evidence_score",
            "description": ("**证据/结论可信度评分（只读，纯函数）**：输入一条规则的 `facts`（每条事实带 "
                            "`status`(present/absent_verified/unavailable) / `confidence` / `source_type` / "
                            "`required` / `quote` / `locator`）与 `checks`（fact_check 的 verdict），"
                            "输出 `{score, level, gate, parts, reasons}` ✓。"
                            "`gate=insufficient` ⇒ 结论只能是**无法判定** ✓（不得写不符合 ✗）。"
                            "`rule_judge` 必须调用本工具产出可信度 ✓，不要自己估 ✗。"),
            "inputSchema": {"type": "object", "properties": {
                "facts": {"type": "array", "description": "该规则 required 的事实列表（见上）"},
                "checks": {"type": "array", "description": "fact_check 结果：[{verdict: supported|not_supported|insufficient}]"},
                "threshold": {"type": "number", "description": "阈值，默认 0.60"}},
                "required": ["facts"]},
        },
        {
            "name": "knowledge_lookup",
            "description": ("**统一检索入口（只读）**：**默认 `mode=\"domain\"`（领域知识，第一步就用它）** —— "
                            "**必须传 `session_no`**；domain 模式固定使用会话智能体的 `domain_kb`，"
                            "**`kb_id` 完全忽略**；`query` 空格分隔 = OR；不给 query ⇒ 返回按活动分组的任务（goal/io/roles）；先选任务，再 page 读步骤；"
                            "任务选定后用 `mode=\"page\"` 读步骤；规则用 `mode=\"rules\"`，其它对象用 `mode=\"search\"`。"
                            "库范围由**会话绑定的智能体配置**决定（`【库范围】` + UI 挂载库/全部库）；"
                            "非 domain 模式传了范围外的库会被 `out_of_scope` 拒绝。"
                            "`work_kb` 的 `本轮目标库` / `《指定工作库》` 等占位符视为多工作库。"
                            "`keyword/instances/route/path/semantic` 为**兼容保留**，新写请用 domain/page/search/rules。"),
            "inputSchema": {"type": "object", "properties": {
                "kb_id": {"type": "string"},
                "mode": {"type": "string",
                         "description": ("**domain（默认，领域知识）** | page | search | rules"
                                         "（`keyword/instances/route/path/semantic` 兼容保留，不建议）。"
                                         "domain：必须 session_no，固定用 domain_kb，kb_id 忽略；query 空格=OR；"
                                         "无 query ⇒ 按活动分组的任务（goal/io/roles）；"
                                         "page：按 slug/标题取整页（可用标题关键词）；search：类范围+多词；"
                                         "rules：规则契约（spec=direct:/policy:/influencer:/ask）")},
                "query": {"type": "string",
                          "description": ("keyword/instances/route 的查询：`a b`=AND、`a|b`=OR、\"短语\"、-排除；"
                                          "**page 模式**：slug（可带/不带库名前缀）或标题关键词")},
                "slug": {"type": "string",
                         "description": "page 模式的 slug（与 query 二选一；给了优先用 slug）"},
                "spec": {"type": "string",
                         "description": ("rules 模式的 spec：`direct:<规则slug,…>` | `policy:<策略名/slug 片段>` | "
                                         "`influencer:<影响因素名/slug 片段>`（影响因素→影响手段→策略→规则的链路口径，"
                                         "**影响类问题优先用它**）| `ask`（**只回策略清单、不含规则**，仅确需全量清单时用）"
                                         "| `path:…`（预留）")},
                "cls": {"type": "string",
                        "description": "显式本体类（instances 必填；keyword 可给多个用逗号分隔）"},
                "page_type": {"type": "string", "description": "只查某页类型（可与 cls 并用）"},
                "start": {"type": "string", "description": "path 模式的起始 slug"},
                "depth": {"type": "integer", "description": "path 模式深度（1-4，默认 2）"},
                "kb_ids": {"type": "array", "items": {"type": "string"}},
                "auto_widen": {"type": "boolean",
                               "description": "保留位（默认 false：父类扩大只在 suggestions 里给 args）"},
                # 2026-10-24（需求 2 · A/B）：本体提示开关 + 遥测字段
                "ontology_hint": {"type": "boolean",
                                  "description": ("是否**提示用本体规划查询**（默认取 env `BODHI_ONTOLOGY_HINT`=on）："
                                                  "true ⇒ 回 `plan/strategy/suggestions/next`；"
                                                  "false ⇒ 只回 `hits/counts`（对照组基线，**不猜**）")},
                "session_no": {"type": "string",
                               "description": ("WeKnora 会话编号（**必填**）：用于 kb_scope / 智能体配置解析；"
                                               "不要省略、不要自编。")},
                "question": {"type": "string",
                             "description": "用户**原始问题**（只进遥测日志/同类问题聚类；检索仍用 `query`）"},
                # 2026-10-24（A/B · C1 口径）：问-轮边界（`lookup_turn_begin` 的 turn_id）
                "turn_id": {"type": "string",
                            "description": ("本轮编号（先调 `lookup_turn_begin` 拿）：用于判"
                                            "\"本轮首个检索动作是否就是本工具\"，**只进遥测** ✓")},
                "first_step": {"type": "boolean",
                               "description": ("自报\"本工具是本轮第一个检索动作\"（true/false）；"
                                               "与门禁判定不一致会计入数据质量 ⚠️")},
                "limit": {"type": "integer"}},
                "required": ["session_no"]},
        },
        {
            "name": "lookup_turn_begin",
            "description": ("**A/B 轮次边界（只读，不做检索）**：每收到一个用户问题，**第一个工具调用**应当是它。"
                            "返回 `turn_id`，随后调 `knowledge_lookup(..., turn_id=…, first_step=true/false, "
                            "session_no=…, question=…)`。它只落一行边界日志（`logs/lookup_turns_*.jsonl`），"
                            "**不查库、不改数据、不影响命中** ✓ —— 存在的唯一理由：让服务端能判"
                            "\"这一问的首个检索动作是不是 knowledge_lookup\"（检索 A/B 的样本准入条件）。"),
            "inputSchema": {"type": "object", "properties": {
                "session_no": {"type": "string", "description": "WeKnora 会话编号（必填：按会话统计成败）"},
                "question": {"type": "string", "description": "用户原始问题（必填：同类问题聚簇）"},
                "kb_ids": {"type": "array", "items": {"type": "string"},
                           "description": "本问打算检索的库（可选，仅记录）"}},
                "required": ["session_no", "question"]},
        },
        {
            "name": "page_attributes_set",
            "description": ("**改一页的数据属性（方案 D，写）**：entity 模式的知识页 —— 正文是**只读渲染**、"
                            "数据属性是**事实源**。给 `patch`（键=本体数据属性，可带/不带模块前缀；"
                            "空串 = 删键），本工具**三处同写**：`page_metadata.ontology.attributes` + "
                            "图节点属性 + 正文属性段（**标题式**重渲染，不截断）。"
                            "只接受 **entity 渲染模式**的页；报告/文档类（document）**以正文为主**会被拒"
                            "（请直接改正文）。键必须是该类本体面声明过的数据属性，否则拒并列出可用键。"
                            "幂等；写前快照 + `version+1`（可回退）；**默认 `dry_run=true`**（只回 diff）。"),
            "inputSchema": {"type": "object", "properties": {
                "kb_id": {"type": "string"},
                "slug": {"type": "string"},
                "patch": {"type": "object",
                          "description": "要改的数据属性 `{键: 值}`（键可带本体前缀）；值为空串 = 删键"},
                "actor": {"type": "string", "description": "操作者（记进回执；面板/人/智能体）"},
                "dry_run": {"type": "boolean", "description": "默认 true：只回 diff，不写库"}},
                "required": ["kb_id", "slug", "patch"]},
        },
        {
            "name": "rebuild_data_objects",
            "description": ("**重建 DataObject 正文（写；默认 dry_run）**：按当前数据属性 + 图关系 + 绑定边"
                            "重新生成属性段与 `bodhi-ext-contract` 块（旧重复块会被清掉）。"
                            "**只处理 `bpmn:DataObject`**；不改任务页/模板/报告，不调用大模型。"
                            "`slugs` 省略 ⇒ 本库全部 DataObject；先看 `before/after` 计数，"
                            "确认后 `dry_run=false`。"),
            "inputSchema": {"type": "object", "properties": {
                "kb_id": {"type": "string"},
                "slugs": {"type": "array", "items": {"type": "string"},
                          "description": "只重建这些 DataObject slug（省略=全库）"},
                "dry_run": {"type": "boolean", "description": "默认 true：只回预览，不写库"}},
                "required": ["kb_id"]},
        },
        {
            "name": "reference_lookup",
            "description": ("**取参考规范（只读）**：按规则里的「参考规范」（`bmm:ruleReference`，URL 或规范名）"
                            "找**规范内容**：① 知识库文档/附件同名 → 回 `knowledge_id`（正文用 `doc_outline` 取）；"
                            "② 知识库 wiki 页标题/slug 命中 → 直接回正文片段；③ `allow_fetch=true` 且是 URL → 抓取并剥 HTML"
                            "（**内网友好**：`BODHI_HTTP_PROXY` 代理 / `BODHI_REF_TIMEOUT` 超时 / `BODHI_REF_HOSTS` 白名单；"
                            "失败回**结构化** `reason=timeout｜dns｜tls｜blocked｜http_4xx`，不再只给一句 note）。"
                            "URL 且 `allow_fetch=false` 会回 `reason=fetch_disabled` + 提示。都找不到 → `found=false`：按技能口径标"
                            "「参考规范不可得」，**只按规则原文判定，不要编造规范内容**。"),
            "inputSchema": {"type": "object", "properties": {
                "kb_id": {"type": "string"},
                "reference": {"type": "string", "description": "规则里的参考规范（URL / 规范名 / 文件名）"},
                "allow_fetch": {"type": "boolean", "description": "允许抓取 http(s) URL（默认 false）"},
                "max_chars": {"type": "integer"},
                "timeout": {"type": "number",
                            "description": "单次抓取超时秒（默认 8；也可用 BODHI_REF_TIMEOUT）"},
                "turn_id": {"type": "string",
                            "description": "A/B 轮次编号（可选，仅用于判\"本轮首个检索动作\"）"}},
                "required": ["reference"]},
        },
        {
            "name": "image_extract",
            "description": ("**多模态识别·取图（只读）**：取文档**内嵌图**——WeKnora 把 docx/pptx 的图抽成正文里的 "
                            "markdown 引用 `![alt](resource://id)`（存于 `chunks.content`）。本工具把它取出来交给"
                            "**会话多模态模型**识别；识别按技能 `multimodal_extraction` 的**契约 v0 + 门禁 1–4** 输出"
                            "（nodes/edges/annotations/ambiguity/knowledgeGaps/todo，每条带 bbox/evidence+confidence），"
                            "再经 `save_knowledge` 落库（务必带 session_no）。\n"
                            "**DEPRECATED（2026-11-05）**：**外部文档（04 的 doc_id）请改用 "
                            "`ext_doc_parse(action=\"image_read\")`** —— 直接出结构化文本，"
                            "不回 base64（本工具的 `data_url` 会被 WeKnora 24000 字符截断）。"),
            "inputSchema": {"type": "object", "properties": {
                "kb_id": {"type": "string"},
                "knowledge_id": {"type": "string", "description": "文档 id 或标题（含匹配）"},
                "figure_no": {"type": "integer", "description": "只要第几张图（缺省全部）"}}},
        },
        {
            "name": "doc_outline",
            "description": ("**领域建模 v2 的入口**：按切片**父子关系**把一个文档组织成"
                            "\"大小合适\"的上下文批次（父块正文 + 子块用于定位），把"
                            "**一次交互的输入 token 上限**（`budget_tokens`）当会话参数。"
                            "用法：先 `doc_outline(kb_id, knowledge_id, budget_tokens)` 拿**本批正文** → "
                            "只从本批抽节点/关系 → `save_knowledge(stage=\"graph\", mode=\"apply\", session={...})` "
                            "落库 → 用回执的 `session.next_cursor` 取下一批，直到 `done=true`。"
                            "**超时/被截断就把 budget_tokens 调小**（8000→4000→2000）重跑本工具。"
                            "`with_text=false` 只要地图（标题/规模）。"),
            "inputSchema": {"type": "object", "properties": {
                "kb_id": {"type": "string", "description": "知识库 UUID 或名称"},
                "knowledge_id": {"type": "string", "description": "文档 id 或标题（本篇要建模的文档）"},
                "budget_tokens": {"type": "integer",
                                  "description": "本批上下文 token 上限（会话参数；默认取 BODHI_ROUND_BUDGET_TOKENS=8000）"},
                "cursor": {"type": "integer", "description": "从第几个上下文单元开始（上一批的 next_cursor）"},
                "batches": {"type": "integer", "description": "本次取几批（默认 1）"},
                "with_text": {"type": "boolean", "description": "是否返回本批正文（默认 true）"},
                "turn_id": {"type": "string",
                            "description": "A/B 轮次编号（可选，仅用于判\"本轮首个检索动作\"）"},
            }, "required": ["kb_id", "knowledge_id"]},
        },
        {
            "name": "extract_state",
            "description": ("**领域建模会话的页索引与进度**：每轮落库的页面**名称 + 会话编号**"
                            "（`pages: [{no, title, slug, type, round_no}]`）、已做轮次、游标、"
                            "待确认候选关联。用途：上下文里不必复述全文 —— 引用编号/slug 即可；"
                            "跨会话续跑也先调它对齐进度。`action=\"reset\"` 清空该文档的会话状态。"),
            "inputSchema": {"type": "object", "properties": {
                "kb_id": {"type": "string", "description": "知识库 UUID 或名称"},
                "knowledge_id": {"type": "string", "description": "文档 id/标题；留空 = 该库全部文档会话"},
                "action": {"type": "string", "enum": ["get", "reset"], "description": "默认 get"},
            }, "required": ["kb_id"]},
        },
        {
            "name": "retag_preview",
            "description": ("**改本体类型 · 第一步（只读预览）**：算改类型后的影响面 —— "
                            "① 新 slug（`模块/类/名称`）；② 引用了该页的地方（关系行 / out_links / 正文 / "
                            "`## 溯源` / `page_metadata` / **建模会话状态**）；③ 预计 domain-range 违规；"
                            "④ 需要用户确认的风险项 `required_risks`；⑤ **ticket**（影响面指纹）。"
                            "流程：本工具 → **把影响面与风险念给用户**、等用户明确同意 → "
                            "用**同一 ticket** 调 `retag_apply`。**不要跳过预览直接改类型**。"),
            "inputSchema": {"type": "object", "properties": {
                "kb_id": {"type": "string", "description": "目标知识库（会话绑定多库时必须明确，否则被拒）"},
                "kb_ids": {"type": "array", "items": {"type": "string"},
                           "description": "会话绑定的库清单（见 runtime_context 的 bound_knowledge_bases）"},
                "confirm_kb_match": {"type": "boolean", "description": "kb_id 模糊匹配命中唯一库时的二次确认"},
                "slug": {"type": "string", "description": "要改类型的页 slug（如 ea/step/某步骤）"},
                "new_type": {"type": "string", "description": "目标本体类型（prefixed，如 ea:Activity）"},
            }, "required": ["kb_id", "slug", "new_type"]},
        },
        {
            "name": "retag_apply",
            "description": ("**改本体类型 · 第二步（执行）**：迁移 slug + 改写所有引用（关系行 / out_links / "
                            "正文 / 溯源 / 元数据）+ 改写建模会话状态；页 id 不变，可回滚。"
                            "**必须**带 `ticket`（来自同一影响面的 `retag_preview`）与 `acknowledge_risks`"
                            "（与 preview 返回的 `required_risks` 完全一致）—— 缺一即拒；ticket 不匹配"
                            "（例如引用变了）也会被拒，需要重新 preview。调用前必须已获得用户明确同意。"),
            "inputSchema": {"type": "object", "properties": {
                "kb_id": {"type": "string"},
                "kb_ids": {"type": "array", "items": {"type": "string"}},
                "confirm_kb_match": {"type": "boolean"},
                "slug": {"type": "string"},
                "new_type": {"type": "string"},
                "ticket": {"type": "string", "description": "retag_preview 返回的 ticket（必须原样带回）"},
                "acknowledge_risks": {"type": "array", "items": {"type": "string"},
                                      "description": "用户确认过的风险项（= preview 的 required_risks，如 "
                                                     "['url_break','refs_rewrite','agent_session']）"},
            }, "required": ["kb_id", "slug", "new_type", "ticket", "acknowledge_risks"]},
        },
        {
            "name": "context_scan",
            "description": ("**跨库上下文扫描（只读）**：把「跨库同名 / 同实例」的知识页聚成**一张**候选表 —— "
                            "判据 L1 归一化 `slug` 字面同名（用户口径）+ L2 本体类 + 归一化标题相同（原 F1）；"
                            "每组给出 `signals`（标题/类/定义相似度/关系签名）与**建议结论**"
                            "（`equivalent` 同义 / `distinct` 异义 / `unknown` 需人判）、`required_risks`、`ticket`。"
                            "**同名不等于同义**：本工具只出建议，绝不自动改任何页；"
                            "同义 → 让用户指认「企业共享概念模型」里的概念页；异义 → 登记 ACL 映射（二期两段式 apply）。"
                            "写入路径见 docs/context-mapping-plan.md §7/§13。"),
            "inputSchema": {"type": "object", "properties": {
                "kb_ids": {"type": "array", "items": {"type": "string"},
                           "description": "要一起比较的知识库（省略=全部活着的库；本体库与共享概念库不参与分组）"},
                "limit": {"type": "integer", "description": "最多返回多少条候选（默认 200）"},
                "write": {"type": "boolean", "description": "是否落扫描报告到 state/context_map/（默认 true；只写我们自己的状态目录）"},
            }},
        },
        {
            "name": "context_lookup",
            "description": ("**跨库上下文查询（只读，检索前用）**：给定 `slug`（或 `q` 关键词）→ 返回该页在**各库**的"
                            "同名页、已挂的企业标准概念（`page_metadata.same_as`）、ACL 映射、"
                            "引用它的页（`depended_by`），以及 `warnings`（如 `same_name_no_decision` = "
                            "跨库同名但**没有任何裁决** ← 跨库引用最危险的场景）。"
                            "**跨库引用前必须先查这个**：不得因为 slug 相同就假定同义。"),
            "inputSchema": {"type": "object", "properties": {
                "slug": {"type": "string", "description": "精确 slug（如 ea/businessentity/客户信息）"},
                "q": {"type": "string", "description": "关键词（按 slug/标题模糊找，再展开跨库同名组）"},
                "kb_ids": {"type": "array", "items": {"type": "string"},
                           "description": "会话绑定的库（仅回显/限定）"},
                "turn_id": {"type": "string",
                            "description": "A/B 轮次编号（可选，仅用于判\"本轮首个检索动作\"）"},
            }, "required": []},
        },
        {
            "name": "context_page",
            "description": ("**跨库上下文渲染（只读）**：领域页 ←（**同名 slug**）→「企业共享概念模型」页 的关系视图。"
                            "返回：① 概念页（企业标准名称/定义 + `## 各领域映射` 表）；② 同名领域页清单（含类/版本）；"
                            "③ ACL 映射；④ **经企业概念转换**的中转关系；⑤ `warnings`"
                            "（`concept_page_missing` / `cross_kb_reference_forbidden` / `same_name_no_decision`）。"
                            "口径：**领域库不写 uuid、不互相引用**；关系统一按 slug 同名查概念库，"
                            "跨域关系只能经概念页转换（docs/context-mapping-plan.md §13.11）。"),
            "inputSchema": {"type": "object", "properties": {
                "slug": {"type": "string", "description": "领域页 slug（与概念页同名）"},
                "q": {"type": "string", "description": "关键词（按 slug/标题找页，再渲染）"},
                "kb_id": {"type": "string", "description": "本库 id（给了才能判定「本页是否跨库引用」）"},
            }},
        },
        {
            "name": "context_concept_apply",
            "description": ("**把某同名组落成「企业共享概念模型」里的概念页（写路径）**：概念页 slug 与领域页**同名**、"
                            "`page_type` = 该组本体类；正文含「标准定义 + 各领域映射表」（**映射关系的事实源**）。"
                            "**必须**：先 `context_scan`/人读预览拿 `ticket`、带 `acknowledge_risks`（= preview 的 "
                            "`required_risks`）、且**对企业共享概念模型库有写权限**（服务端按 `X-Bodhi-Tenant` 判）。"
                            "领域库**零写入**（不动领域页/版本）；概念页版本化可回滚（`context_concept_rollback`）。"),
            "inputSchema": {"type": "object", "properties": {
                "slug": {"type": "string", "description": "组内 slug（与概念页同名）"},
                "ticket": {"type": "string", "description": "预览返回的 ticket（原样带回）"},
                "acknowledge_risks": {"type": "array", "items": {"type": "string"},
                                      "description": "用户确认过的风险（= preview 的 required_risks）"},
                "definition": {"type": "string", "description": "企业标准定义（可空 → 用组内首选页摘要）"},
                "standard_name": {"type": "string", "description": "企业标准名称（可空 → 用标题）"},
                "actor": {"type": "string", "description": "操作者标识（记进概念页元数据与记录）"},
            }, "required": ["slug", "ticket", "acknowledge_risks"]},
        },
        {
            "name": "context_authority",
            "description": ("**权威/副本（只读）**：某跨库同名组的「谁是企业权威、谁是只读副本」分工与影响面 —— "
                            "master（唯一可编辑）、replicas（含是否 `local_drift`/`outdated`）、需要的风险确认与 ticket。"
                            "口径：同义知识**认定一个领域为权威**，其它领域**只读**、只能 `authority_pull` 从权威复制。"),
            "inputSchema": {"type": "object", "properties": {
                "slug": {"type": "string", "description": "同名组的 slug（概念页同名）"},
                "master": {"type": "string", "description": "候选权威库（id/前缀/精确库名）；留空=用概念页已登记的"},
            }, "required": ["slug"]},
        },
        {
            "name": "kb_import",
            "description": ("**运维 · 导入知识库**：把导出的**目录/zip** 导入到指定知识库（或 `new_kb` 现建/复用同名库），"
                            "按 (kb, slug) 先删后插（幂等）；`verify=true` 默认**立刻做 PG + Neo4j 六项一致性比对**"
                            "（页内容/页链/目录/版本/图节点/图边），回执给 `verify_ok`。"),
            "inputSchema": {"type": "object",
                            "properties": {"source": {"type": "string", "description": "导出目录或 zip 的路径/文件名（默认在服务端 exports/ 下找）"},
                                           "kb_id": {"type": "string", "description": "导入到该既有库"},
                                           "new_kb": {"type": "string", "description": "或：新建/复用同名库（与 kb_id 二选一）"},
                                           "keep_ids": {"type": "boolean", "description": "保留原 UUID（跨实例迁移建议 true）"},
                                           "verify": {"type": "boolean", "description": "默认 true：导入后比对"}},
                            "required": ["source"]},
        },
        {
            "name": "retag_rollback",
            "description": ("**回滚一次类型迁移**（运维用）：按 apply 留下的迁移记录 "
                            "`state/retag/<ticket>.json` 恢复 slug / 类型 / 正文 / 引用 / 会话状态；幂等。"),
            "inputSchema": {"type": "object", "properties": {
                "kb_id": {"type": "string"},
                "kb_ids": {"type": "array", "items": {"type": "string"}},
                "confirm_kb_match": {"type": "boolean"},
                "ticket": {"type": "string", "description": "要回滚的那次迁移 ticket"},
            }, "required": ["kb_id", "ticket"]},
        },
        {
            "name": "context_authority_apply",
            "description": ("**权威/副本裁决（写）**：`action=decide` 把某跨库同名组的**权威库**写进企业共享概念页"
                            "（`master`），其余为副本；`action=pull` 从权威**复制正文**到副本页；"
                            "`action=detach` **解除副本绑定**（把该库从「## 权威与副本」表摘掉 + 副本页自述改 "
                            "`role=detached` ⇒ 该库恢复可本地编辑；**不删副本页**；幂等）。"
                            "**必须先跑 `context_authority` 看影响面并拿到用户确认** ✓。"
                            "`detach` 传 `apply=false` 只预览（回影响面 + 风险 + ticket）。"),
            "inputSchema": {"type": "object", "properties": {
                "action": {"type": "string", "enum": ["decide", "pull", "detach"]},
                "slug": {"type": "string", "description": "同名组的 slug（概念库里的企业标准页）"},
                "master": {"type": "string", "description": "decide：权威库（id/名）"},
                "kb": {"type": "string", "description": "pull/detach：副本库（id/名）"},
                "ticket": {"type": "string", "description": "来自预览的影响面指纹"},
                "acknowledge_risks": {"type": "array", "items": {"type": "string"},
                                      "description": "必须与预览回的 required_risks 完全一致"},
                "actor": {"type": "string"},
                "apply": {"type": "boolean",
                          "description": "detach 专用：false=只预览（默认 true 表示执行）"}},
                "required": ["action", "slug"]},
        },
        {
            "name": "context_concept_rollback",
            "description": ("**回滚一次概念页 apply（写，2026-10-19 恢复 ✓）**：按 `state/context_map/history/<ticket>.json` 恢复旧正文或删除新建概念页；幂等。参数：`ticket`"),
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "page_copy",
            "description": "复制一页（保留本体类型/数据属性/来源与关系；源页只读不改）。new_slug 缺省 <src>-copy。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "kb_id": {"type": "string", "description": "目标知识库（写库解析口径同 save_knowledge）"},
                    "src_slug": {"type": "string", "description": "源页 slug"},
                    "new_slug": {"type": "string", "description": "副本 slug（缺省 <src>-copy）"},
                    "new_title": {"type": "string", "description": "副本标题（缺省 <原标题>（副本））"},
                    "copy_relations": {"type": "boolean", "description": "是否复制关系边（默认 true）"},
                },
                "required": ["kb_id", "src_slug"],
            },
        },
        {
            "name": "rule_publish",
            "description": "规则发布：体检+评测双门禁通过才写库；回执给规则集 hash_before/hash_after（hash 变化=发布生效）。默认 dry_run。",
            "inputSchema": {"type": "object", "properties": {"kb_id": {"type": "string"}, "spec": {"type": "string", "description": "规则集标识（如 policy:<策略名> 或 spec 片段）"}, "apply": {"type": "boolean", "description": "true 才真正写库（默认 false=dry_run）"}}, "required": ["kb_id", "spec"]},
        },
        {
            "name": "metric_compute",
            "description": "计算知识库基础指标（页数/类型分布/版本/来源覆盖[/规则数]）：同输入同结果 + 同 hash（可复算），每个指标自带 formula 口径。",
            "inputSchema": {"type": "object", "properties": {"kb_id": {"type": "string"}, "spec": {"type": "string", "description": "规则集标识（仅 with_rules=true 时用）"}, "with_rules": {"type": "boolean", "description": "是否附带规则数指标（默认 false）"}}, "required": ["kb_id"]},
        },
        {
            "name": "ext_attach_probe",
            "description": ("**只读探测会话附件（排障/普查）**：列 `/data/files/<tenant>/exports/chat_attachment_*`，"
                            "回目录、最新一份（名/大小/mtime）、可读性；给 `session_no` 时另查会话记录的 "
                            "`messages.attachments`。**不写任何数据**；it_platform 侧不参与（零 PG/零 docker）。"),
            "inputSchema": {"type": "object", "properties": {
                "session_no": {"type": "string", "description": "WeKnora 会话编号（可选）"},
                "doc_title": {"type": "string", "description": "文件名关键字（可选）"},
                "limit": {"type": "integer", "description": "最多列几份（默认 10）"}}},
        },
        {
            "name": "ext_doc_push",
            "description": ("**把会话附件推给 it_platform 并绑定流程档案**：读容器里的附件 → "
                            "`POST {IT_MCP_PUBLIC_BASE}/files/<doc_id>`（it_platform 侧自动 attach 到该编号）→ "
                            "回 `{doc_id,size,sha256,url,flow}`。文件存在外部系统里，正文再用 `ext_doc_parse` 取；"
                            "附件不在容器里 ⇒ `attachment_not_found`（让用户重传，不猜 ✗）。"),
            "inputSchema": {"type": "object", "properties": {
                "review_no": {"type": "string", "description": "流程编号（外层主键，必填）"},
                "doc_title": {"type": "string", "description": "文件名（同名多份时必须给；不传取最新）"},
                "session_no": {"type": "string", "description": "会话编号（配合 messages.attachments 探测）"},
                "doc_id": {"type": "string", "description": "自定义 doc_id（缺省按内容 hash 生成）"},
                "actor": {"type": "string"}, "title": {"type": "string"}},
                "required": ["review_no"]},
        },
        {
            "name": "ext_doc_parse",
            "description": ("**解析外部文档（本地解析，不共享磁盘）**：`GET /files/<doc_id>` 取原件 → "
                            "PDF 走 docreader（bytes 从 stdin 进容器）/ DOCX 标准库 / 文本直读。"
                            "正文**逐字**返回（不改写 ✗）。\n"
                            "- `outline`：章节树（每节 `figures` 数量 + `figures_total`）\n"
                            "- `section`：逐字正文 + `figures[]`（figure_no/page/name/bytes/caption/url/section）"
                            "+ `figure_placeholders[]`（`[[图N｜pX｜文件名｜url｜图注]]`，自带定位信息）\n"
                            "- `image_read`：**识图**（一次一张，`figure_no` 或 `figure_name` 定位；"
                            "受 `BODHI_VLM_RPM` 限流、同图同问题命中缓存不占额度）→ "
                            "`contract{nodes,edges,annotations,ambiguity,watermark,gate}`；"
                            "`detail=compact`（默认）不带 bbox，`full` 带归一化 bbox。"
                            "**图内信息不得凭正文臆断**；`rate_limited`/`vlm_failed` 是「没调到」≠「图上没有」\n"
                            "- `image`：**已下线**（不再回 base64）⇒ 回 `action_removed` + 指引\n"
                            "- `full`：全部章节 + 图清单（元数据）"),
            "inputSchema": {"type": "object", "properties": {
                "doc_id": {"type": "string", "description": "it_platform 的 doc_id（ext_doc_push 回执里给）"},
                "action": {"type": "string",
                           "enum": ["outline", "section", "image_read", "full"]},
                "section_path": {"type": "string"}, "cursor": {"type": "integer"},
                "limit_chars": {"type": "integer"},
                "figure_no": {"type": "integer",
                              "description": "image_read 用：第几张图（取 section.figures[].figure_no）"},
                "figure_name": {"type": "string",
                                "description": "image_read 用：文件名（占位符里的名字；与 figure_no 二选一）"},
                "question": {"type": "string",
                             "description": "image_read 用：本次关注点（如「部署方式与灾备方式」）"},
                "detail": {"type": "string", "enum": ["compact", "full"],
                           "description": "image_read 用：compact（默认，无 bbox）/ full（带 bbox）"},
                "doc_title": {"type": "string"}},
                "required": ["doc_id"]},
        },
        {
            "name": "ext_table",
            "description": ("**按业务对象映射返回台账行 / 可选 Markdown 表**："
                            "默认只回 `rows + columns + ref_block`；报告清单节需要表体时传 "
                            "`include_markdown=true`。列名/列序/枚举取 `DataObject` 绑定的 `fieldMap`；"
                            "未写映射退回契约 labels。只读；外部服务只提供数据行，**排版在知识侧** ✓"),
            "inputSchema": {"type": "object", "properties": {
                "kb_id": {"type": "string", "description": "业务对象所在库（可省 ⇒ 按 object 全库反查）"},
                "object": {"type": "string", "description": "DataObject 页 slug（列口径与主键从该对象来）"},
                "keys": {"type": "object", "description": "主键名→值（外层键取值 = 台账分片）"},
                "review_no": {"type": "string", "description": "等价简写：外层主键值"},
                "columns": {"type": "string",
                            "description": "要展示的字段子集（逗号分隔；顺序仍按对象映射）"},
                "include_markdown": {"type": "boolean",
                                     "description": ("默认 false：只回 rows + columns/ref_block；"
                                                     "报告组文需要表体时传 true，回 markdown（不再回 rows）")},
                "title": {"type": "string", "description": "页面标题（缺 review_no 时按页面上下文解析）"}},
                "required": ["object"]},
        },

        {
            "name": "metric_trace_plan",
            "description": ("**指标归因/溯源只读计划**：解析指标事实→明细事实的 join key、"
                            "派生指标 operand、指标到明细字段的聚合表达式；返回 fact_relation / "
                            "derived_metric_operand / metric_trace 差异。不写库、不执行 SQL。"),
            "inputSchema": {"type": "object", "properties": {
                "metric_id": {"type": "string"},
                "metric_code": {"type": "string", "description": "指标 code，可空；空时按 fact_id 取全部指标"},
                "fact_id": {"type": "string", "description": "指标事实 ID"},
                "detail_fact_id": {"type": "string", "description": "明细事实 ID；也可在 answers.relation.to_fact_id 给"},
                "scenario_ids": {"type": "array", "items": {"type": "string"}},
                "answers": {"type": "object",
                            "description": ("relation{join_keys,cardinality,relation_type}、"
                                            "derived_operands[{metric,operand,role,ordinal}]、"
                                            "traces{指标:{detail_field,aggregation_expression}}")},
                "relation_id": {"type": "string"}},
                "required": ["fact_id"]},
        },
        {
            "name": "metric_trace_apply",
            "description": ("**指标归因/溯源唯一写入口**：confirm=true + plan_id + dry_run=false；"
                            "事务写 fact_relation / derived_metric_operand / metric_trace，"
                            "再同步事实页与图边。"),
            "inputSchema": {"type": "object", "properties": {
                "kb_id": {"type": "string"},
                "plan_id": {"type": "string"},
                "confirm": {"type": "boolean"},
                "dry_run": {"type": "boolean"},
                "metric_id": {"type": "string"},
                "metric_code": {"type": "string"},
                "fact_id": {"type": "string"},
                "detail_fact_id": {"type": "string"},
                "scenario_ids": {"type": "array", "items": {"type": "string"}},
                "answers": {"type": "object"},
                "relation_id": {"type": "string"},
                "session_no": {"type": "string"}},
                "required": ["kb_id", "plan_id", "confirm", "fact_id"]},
        },
        {
            "name": "metric_trace_lookup",
            "description": ("**指标归因/溯源只读查询**：按 metric/fact 返回关系、join key、"
                            "明细字段、聚合表达式、证据场景，供明细下钻 SQL。"),
            "inputSchema": {"type": "object", "properties": {
                "metric_id": {"type": "string"},
                "metric_code": {"type": "string"},
                "fact_id": {"type": "string"}}},
        },

    ]
