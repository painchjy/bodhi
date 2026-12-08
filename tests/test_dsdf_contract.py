"""DSDF MCP 服务身份契约：调用方不再用 service_id 选外部服务。"""
from __future__ import annotations

import os

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SRC = os.path.join(REPO, "tools", "dsdf-mcp", "server.py")
README = os.path.join(REPO, "tools", "dsdf-mcp", "README.md")


def main() -> int:
    text = open(SRC, encoding="utf-8").read()
    readme = open(README, encoding="utf-8").read()
    checks = {
        "_active_service 不再按请求 service_id 拒绝": (
            "requested != config.service_id" not in text
            and "没有可用的 DSDF MCP 服务" not in text),
        "工具 schema 不暴露 service_id": (
            '"service_id": {"type": "string"}' not in text),
        "README 不再宣传 service_id 入参": (
            "service_id?" not in readme
            and "不需要传 `service_id`" in readme),
        "service_id 仍被明确忽略（兼容旧调用）": (
            "deliberately ignored" in text),
    }
    failed = [name for name, ok in checks.items() if not ok]
    print("[DSDF service contract] %s" % ("全绿 ✓" if not failed else "失败 ✗"))
    for name, ok in checks.items():
        print("  %s %s" % ("✓" if ok else "✗", name))
    if failed:
        print("失败项：")
        for name in failed:
            print("  - %s" % name)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
