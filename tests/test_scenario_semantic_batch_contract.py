#!/usr/bin/env python3
"""MCP 边界契约：`scenario_semantic_*` 的批量 / 表角色参数**必须透传**（纯静态，不连库）。

`ke_semantic` 收了 `scenario_ids` / `fact_table` / `dimension_tables`，
但 MCP 侧曾漏传 —— 工具 schema 有参数、handler 却按旧位置参数调，参数被静默丢弃。
这里锁三层，任何一层回退都会红：

1. handler（`srv/handlers/catalog.py`）：三个工具都把三个参数传下去；
2. schema（`srv/schemas.py`）：三个 `inputSchema.properties` 声明 + `additionalProperties=false`
   + `scenario_id`/`scenario_ids` 二选一（`anyOf`）；
3. golden（`tests/golden/tools_schema.json`）：快照里同样带这些属性（防未经确认的漂移）。

跑法：`python3 tests/test_scenario_semantic_batch_contract.py`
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

TOOLS = ("scenario_semantic_validate", "scenario_semantic_plan",
         "scenario_semantic_apply")
BATCH_ARGS = ("scenario_ids", "fact_table", "dimension_tables")


def _handler_block(name: str) -> str:
    """取 `@handle("<name>")` 到下一个 `@handle(` 之间的源码（逐字核对位置参数）。"""
    src = H.read(os.path.join(REPO, "tools", "bodhi-mcp", "srv", "handlers",
                              "catalog.py"))
    start = src.index('@handle("%s")' % name)
    nxt = src.find("@handle(", start + 1)
    return src[start:nxt if nxt > 0 else len(src)]


def test_handlers_forward_batch_args() -> None:
    for name in TOOLS:
        block = _handler_block(name)
        for key in BATCH_ARGS:
            assert 'args.get("%s")' % key in block, (name, key, block[:400])


def test_schema_declares_batch_args() -> None:
    tools = H.tool_definitions()
    for name in TOOLS:
        schema = tools[name]
        assert "_unparsed" not in schema, (name, "schema 切片解析失败")
        props = schema.get("properties") or {}
        assert props.get("scenario_ids", {}).get("type") == "array", (name, props.keys())
        assert props["scenario_ids"].get("items", {}).get("type") == "string", name
        for key in ("fact_table", "dimension_tables"):
            assert set(props.get(key, {}).get("type") or []) == {
                "string", "array", "object"}, (name, key, props.get(key))
        assert schema.get("additionalProperties") is False, name
        assert "scenario_id" in props, name
        assert {"required": ["scenario_id"]} in (schema.get("anyOf") or []), name
        assert {"required": ["scenario_ids"]} in (schema.get("anyOf") or []), name


def test_golden_has_batch_args() -> None:
    golden = json.loads(H.read(os.path.join(H.GOLDEN, "tools_schema.json")))
    for name in TOOLS:
        props = (golden.get(name) or {}).get("properties") or {}
        assert "scenario_ids" in props, (name, sorted(props))
        assert "fact_table" in props and "dimension_tables" in props, name


def test_no_answers_tables_in_schema() -> None:
    src = H.read(H.SCHEMAS)
    for name in TOOLS:
        start = src.index('"name": "%s"' % name)
        seg = src[start:start + 3000]
        assert "answers.tables" not in seg and "tables{表" not in seg, name
        assert re.search(r'"tables"\s*:', seg) is None, name


def main() -> int:
    checks = {}
    for fn in (test_handlers_forward_batch_args, test_schema_declares_batch_args,
               test_golden_has_batch_args, test_no_answers_tables_in_schema):
        try:
            fn()
            checks[fn.__name__] = True
        except Exception as exc:  # noqa: BLE001
            checks[fn.__name__] = False
            print("✗ %s: %r" % (fn.__name__, exc))
    return H.report(checks, "scenario_semantic 批量/表角色 MCP 契约")


if __name__ == "__main__":
    sys.exit(main())
