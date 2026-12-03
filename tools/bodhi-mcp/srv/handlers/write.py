"""页面写切片（A1-4 + A1-8）：`save_knowledge` / `page_copy` / `rule_publish` / `metric_compute` / `page_attributes_set`。

迁移来源：`server.py::_call_tool_impl` 里对应的 `if name == "…"` 分支（**参数解析逐字照搬**）✓
实现：`srv/knowledge_write.py`（写库编排，A1-8 迁入）/ `ke_page_ops` / `ke_rule_publish` / `ke_metrics` / `ke_pages`

2026-10-24（A1-8）：`save_knowledge` 已迁入 `srv/knowledge_write.py` ⇒ 本切片接管它的分发，
`server.py` 的 if 链**清零**（注册表 37/37 全覆盖 ✓）。

`page_attributes_set.dry_run` 做**字符串布尔**兼容（MCP 客户端可能传 `"false"`），原样保留 ✓
"""
from __future__ import annotations

import ke_ext_tools
import ke_metrics
import ke_page_ops
import ke_pages
import ke_rule_publish
from srv.handlers import handle
from srv.knowledge_write import save_knowledge


@handle("page_copy")
def page_copy(args: dict) -> dict:
    return ke_page_ops.copy_page(str(args.get("kb_id", "")), str(args.get("src_slug", "")),
                                 str(args.get("new_slug", "")), str(args.get("new_title", "")),
                                 bool(args.get("copy_relations", True)))


@handle("rule_publish")
def rule_publish(args: dict) -> dict:
    return ke_rule_publish.publish_with_hash(str(args.get("kb_id", "")), str(args.get("spec", "")),
                                             bool(args.get("apply", False)))


@handle("metric_compute")
def metric_compute(args: dict) -> dict:
    return ke_metrics.compute(str(args.get("kb_id", "")), str(args.get("spec", "")),
                              bool(args.get("with_rules", False)))


@handle("page_attributes_set")
def page_attributes_set(args: dict) -> dict:
    _pa_dry = args.get("dry_run", True)
    if isinstance(_pa_dry, str):
        _pa_dry = _pa_dry.strip().lower() not in ("0", "false", "no", "off", "")
    return ke_pages.set_page_attributes(str(args.get("kb_id", "")), str(args.get("slug", "")),
                                        args.get("patch") or {},
                                        actor=str(args.get("actor", "")),
                                        dry_run=bool(_pa_dry))


@handle("rebuild_data_objects")
def rebuild_data_objects(args: dict) -> dict:
    _rb_dry = args.get("dry_run", True)
    if isinstance(_rb_dry, str):
        _rb_dry = _rb_dry.strip().lower() not in ("0", "false", "no", "off", "")
    return ke_ext_tools.rebuild_data_objects(
        str(args.get("kb_id", "")), args.get("slugs") or [], dry_run=bool(_rb_dry))


def _compact_result(out: dict, limit: int = 8) -> dict:
    """MCP 回执限长：大 apply 只回前 N 条明细 + total（防 agent 被 24k 工具输出截断）。

    明细仍完整写入 `logs/args`/版本库；`receipt` 给计数，agent 可据此回执。
    """
    if not isinstance(out, dict):
        return out
    for key in ("created", "merged", "page_versions"):
        val = out.get(key)
        if isinstance(val, list) and len(val) > limit:
            out[key + "_total"] = len(val)
            out[key] = val[:limit]
            out["details_truncated"] = True
    return out


@handle("save_knowledge")
def save_knowledge_tool(args: dict) -> dict:
    """写库唯一入口（`stage=graph|report`）。**参数解析逐字照搬**原 `if name == "save_knowledge"` 分支 ✓

    职责边界（2026-11-01 用户口径，最终版）：**写库不判领域**。
    - 报告里的台账表/引用块**写成什么、写不写**，由**任务步骤 + 业务对象页规范**决定（智能体侧）；
    - 本工具只做本体/模板层面的校验（章节完整性、模板解析）与落库；
    - 不补块（`auto_ref_block` 已删）、不比对台账/契约（`ke_ext_gate` 已删）、
      不产出 `ext_ref_block` / `ext_gate` / `ext_schema_stale` 之类**领域告警** ✗。
    """
    out = save_knowledge(
        str(args["kb_id"]), stage=str(args.get("stage", "report")),
        model=str(args.get("model", "bmm")), report=args.get("report"),
        nodes=args.get("nodes") or [], edges=args.get("edges") or [],
        relations_only=bool(args.get("relations_only")),
        mode=str(args.get("mode", "dry_run")),
        confirmed_new_applications=args.get("confirmed_new_applications") or [],
        session=args.get("session") or None, kb_ids=args.get("kb_ids") or None,
        confirm_kb_match=bool(args.get("confirm_kb_match")),
        context=str(args.get("context", "")),
        session_no=str(args.get("session_no", "")),
        doc_id=str(args.get("doc_id", "")), intent=str(args.get("intent", "")),
        acknowledge_intent_change=bool(args.get("acknowledge_intent_change", False)),
        projection_write=bool(args.get("projection_write", False)))
    return _compact_result(out)

