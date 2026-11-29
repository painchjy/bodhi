#!/usr/bin/env python3
"""Validate dsdf-mcp source, policy file, independent JDBC settings, and dependencies."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CANDIDATES = (HERE / "tools" / "dsdf-mcp", HERE.parents[2] / "tools" / "dsdf-mcp")
APP = next((p for p in CANDIDATES if (p / "server.py").is_file()), CANDIDATES[-1])
sys.path.insert(0, str(APP))

import jdbc  # noqa: E402
import policy  # noqa: E402
import server  # noqa: E402


def _read_env(path: Path) -> None:
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def _policy_path(explicit: str | None) -> Path:
    return Path(str(explicit or os.environ.get("DSDF_POLICY_FILE")
                    or policy.DEFAULT_POLICY_FILE).strip())


def _print_policy(active: policy.Policy) -> None:
    print("  默认 schema：%s" % (active.default_schema or "(未设置)"))
    print("  allow：%s" % json.dumps(list(active.allow), ensure_ascii=False))
    print("  deny：%s" % json.dumps(list(active.deny), ensure_ascii=False))
    print("  limits：%s" % json.dumps(active.limits(), ensure_ascii=False))
    print("  deny_schemas：%s" % json.dumps(list(active.deny_schemas), ensure_ascii=False))
    print("  deny_functions：%s" % json.dumps(list(active.deny_functions), ensure_ascii=False))
    print("  allow_functions：%s" % json.dumps(list(active.allow_functions), ensure_ascii=False))
    # Predicate text may embed sensitive literals: print patterns + count only.
    print("  row_filters（%d 条，仅 pattern）：%s" % (
        len(active.row_filters),
        json.dumps(list(active.row_filter_tables), ensure_ascii=False)))


def _row_filter_checks(active: policy.Policy) -> list[tuple[str, bool, str]]:
    """Flag row filters that can never match because allow/deny excludes them."""
    outside = sorted({item.pattern for item in active.row_filters
                      if item.schema not in active.allowed_schemas
                      or (item.table is not None
                          and not active.is_allowed(item.schema, item.table))})
    return [("row filters inside allowed scope", not outside,
             "" if not outside else "row filter 指向未授权表：%s" % ", ".join(outside))]


def _check_db(active: policy.Policy) -> list[tuple[str, bool, str]]:
    """Optional live check: exact tables exist + SELECT privilege; schema.* exists."""
    out: list[tuple[str, bool, str]] = []
    exact = [(schema, table) for schema, table in active.allow_patterns if table]
    wildcard = sorted({schema for schema, table in active.allow_patterns if not table})
    if not exact and not wildcard:
        out.append(("策略授权范围", False, "allow 为空：全部拒绝"))
        return out
    try:
        for schema, table in exact:
            rows = jdbc.query(
                "SELECT 1 AS found FROM information_schema.tables "
                "WHERE table_schema=? AND table_name=?", (schema, table))
            exists = bool(rows)
            out.append(("%s.%s 存在" % (schema, table), exists,
                        "" if exists else "information_schema 中不存在"))
            if not exists:
                continue
            rows = jdbc.query(
                "SELECT has_table_privilege(current_user, ?, 'SELECT') AS allowed",
                ("%s.%s" % (schema, table),))
            allowed = bool(rows) and str(rows[0].get("allowed", "")).lower() in ("t", "true")
            out.append(("%s.%s 可 SELECT" % (schema, table), allowed,
                        "" if allowed else "当前账号没有 SELECT 权限"))
        for schema in wildcard:
            rows = jdbc.query(
                "SELECT 1 AS found FROM information_schema.schemata WHERE schema_name=?",
                (schema,))
            exists = bool(rows)
            out.append(("schema %s 存在" % schema, exists,
                        "" if exists else "schema 不存在"))
        rows = jdbc.query("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        superuser = bool(rows) and str(rows[0].get("rolsuper", "")).lower() in ("t", "true")
        out.append(("DB account is not superuser", not superuser,
                    "" if not superuser else "superuser 可绕过表级策略；请改用只读普通账号"))
    except Exception as exc:  # noqa: BLE001
        out.append(("策略与数据库核对", False, jdbc.sanitize(exc)))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--env-file", type=Path)
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--policy", default=None,
                    help="策略文件路径（默认 DSDF_POLICY_FILE 或 %s）"
                         % policy.DEFAULT_POLICY_FILE)
    ap.add_argument("--check-db", action="store_true",
                    help="连库校验策略中的精确表存在且当前账号可 SELECT（默认不连库）")
    args = ap.parse_args()
    if args.env_file:
        _read_env(args.env_file)

    checks: list[tuple[str, bool, str]] = []
    checks.append(("three compatible tools",
                   [tool["name"] for tool in server.TOOLS]
                   == ["list_tables", "describe_table", "run_select"], ""))
    checks.append(("no ke-core database client import",
                   "ke_db" not in sys.modules, ""))

    active: policy.Policy | None = None
    path = _policy_path(args.policy)
    try:
        active = policy.load_policy(path)
    except (policy.PolicyError, OSError) as exc:
        checks.append(("policy file parsed", False, str(exc)))
    else:
        checks.append(("policy file parsed", True, str(path)))
        _print_policy(active)
        checks.append(("policy scope configured", bool(active.allowed_schemas),
                       "allow=%s" % json.dumps(list(active.allow), ensure_ascii=False)))
        checks.extend(_row_filter_checks(active))
        if args.check_db:
            checks.extend(_check_db(active))

    try:
        config = jdbc.load_config()
        jdbc.validate_config(config)
        checks.append(("independent DWS/JDBC configuration", True,
                       "%s:%d/%s" % (config.host, config.port, config.database)))
    except (ValueError, OSError) as exc:
        checks.append(("independent DWS/JDBC configuration", False, str(exc)))

    try:
        probe = subprocess.run(
            [args.python, "-c",
             "import jaydebeapi, jpype; print(jpype.getDefaultJVMPath())"],
            capture_output=True, text=True, check=False)
        jvm_path = (probe.stdout or "").strip()
        available = (probe.returncode == 0 and bool(jvm_path)
                     and (shutil.which("java") or Path(jvm_path).is_file()))
        detail = jvm_path if probe.returncode == 0 else (probe.stderr or probe.stdout).strip()
        checks.append(("JayDeBeApi/JVM available", bool(available), detail))
    except (OSError, RuntimeError) as exc:
        checks.append(("JayDeBeApi/JVM available", False, str(exc)))

    failed = 0
    for label, ok, detail in checks:
        print("%s %s%s" % ("✓" if ok else "✗", label,
                           (" — " + detail) if detail else ""))
        failed += 0 if ok else 1
    print("\n%s（失败 %d 项）" % ("全绿 ✓" if not failed else "失败 ✗", failed))
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
