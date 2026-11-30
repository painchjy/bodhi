#!/usr/bin/env python3
"""Validate dsdf-mcp source, policy file, Phase II settings, and dependencies."""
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

import dynamic_policy  # noqa: E402
import jdbc  # noqa: E402
import policy  # noqa: E402
import server  # noqa: E402
import sql_filter  # noqa: E402

try:  # Phase II-B dependency: SQL scope analysis for required predicates.
    import sqlglot  # noqa: F401
    SQLGLOT_VERSION = getattr(sqlglot, "__version__", "")
except ImportError:  # pragma: no cover - reported as a failed check
    SQLGLOT_VERSION = ""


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


# Static reasons only: selfcheck must never print the predicate (it can embed
# tenant ids or other literals).
_ROW_FILTER_REASONS = (
    ("placeholder", "占位符不受支持（仅支持 :tenant_id / $tenant_id，且需调用参数）"),
    ("cannot be parsed", "谓词无法解析"),
    ("no usable predicate", "谓词为空"),
)


def _row_filter_reason(exc: Exception) -> str:
    text = str(exc).lower()
    for needle, reason in _ROW_FILTER_REASONS:
        if needle in text:
            return reason
    return "仅支持 col = literal / col IN (...) / col IS NULL 与 AND 组合"


def _predicate_checks(filters, label: str = "row filter"):
    """Compile each predicate through sql_filter; never print the ``where``."""
    out: list[tuple[str, bool, str]] = []
    for item in filters:
        title = "%s %s predicate" % (label, item.pattern)
        try:
            # A placeholder is only a shape check here: compile with a dummy id.
            predicate = sql_filter.compile_where(item.where, tenant_id="0")
        except sql_filter.RowFilterInvalid as exc:
            out.append((title, False, _row_filter_reason(exc)))
        else:
            out.append((title, True, "%d 个必需条件" % len(predicate.atoms)))
    return out


def _row_filter_predicate_checks(
        active: policy.Policy) -> list[tuple[str, bool, str]]:
    """Every row filter must be a predicate the Phase II-B check can verify."""
    return _predicate_checks(active.row_filters)


def _security_checks() -> list[tuple[str, bool, str]]:
    """Phase II credentials: presence only; secret values are never printed.

    Since Phase II-A the caller subject arrives as tool arguments, so tickets need
    ``DSDF_TICKET_SECRET`` only.  ``DSDF_CONTEXT_SECRET`` just enables the optional
    signed ``X-Bodhi-Context`` header (future WeKnora patch).
    """
    api_key = str(os.environ.get("DSDF_API_KEY") or "").strip()
    context_secret = str(os.environ.get("DSDF_CONTEXT_SECRET") or "").strip()
    ticket_secret = str(os.environ.get("DSDF_TICKET_SECRET") or "").strip()
    raw_ttl = str(os.environ.get("DSDF_TICKET_MAX_TTL") or "").strip()
    out: list[tuple[str, bool, str]] = [
        ("API key (X-DSDF-API-Key / api_key 参数)", True,
         "已配置（每个请求必校验）" if api_key
         else "未配置（Phase I 兼容，仅限可信网络）"),
        ("caller context (X-Bodhi-Context / 调用参数)", True,
         "已配置（header 会验签；参数路径同样可用）" if context_secret
         else "未配置 header 验签（tenant/user/session 由平台以工具参数注入，本轮不验签）"),
        ("scope ticket", True,
         "已启用（request_scope_ticket 可用）"
         if ticket_secret else "未启用（固定策略照常）"),
    ]
    if raw_ttl:
        valid = raw_ttl.isdigit() and int(raw_ttl) > 0
        out.append(("DSDF_TICKET_MAX_TTL", valid,
                    raw_ttl if valid else "必须是正整数（默认 900）"))
    return out


def _dynamic_policy_checks(explicit: str | None) -> list[tuple[str, bool, str]]:
    """Parse the dynamic policy file; unconfigured is informational, not a failure."""
    target = dynamic_policy.DynamicPolicyRegistry.resolve_path(explicit)
    if not target:
        return [("dynamic policies (optional)", True, "已禁用（仅固定策略）")]
    path = Path(target)
    if not path.is_file():
        return [("dynamic policies (optional)", True,
                 "文件不存在：%s（仅固定策略，request_scope_ticket 不可用）" % path)]
    try:
        registry = dynamic_policy.DynamicPolicyRegistry.load(path)
    except (dynamic_policy.DynamicPolicyError, policy.PolicyError, OSError) as exc:
        return [("dynamic policies parsed", False, str(exc))]
    out: list[tuple[str, bool, str]] = [
        ("dynamic policies parsed", True, "%s（%d 条）" % (path, registry.count))]
    for item in registry.policies:
        # Whitelists are deployment data; print counts, never the values.
        out.append(("%s subjects configured" % item.id, item.subjects.configured,
                    json.dumps(item.subjects.summary(), ensure_ascii=False)
                    if item.subjects.configured
                    else "subjects 全为空：任何主体都不能申请"))
        out.append(("%s state" % item.id, True,
                    "enabled v%d ttl=%ds" % (item.version, item.ttl_seconds)
                    if item.enabled else "disabled（不签发，旧 ticket 失效）"))
        # Phase II-B: the predicate must be verifiable before a ticket is issued.
        out.extend(_predicate_checks(item.policy.row_filters,
                                     label="%s row filter" % item.id))
    return out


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
    ap.add_argument("--dynamic-policies", default=None,
                    help="动态策略文件路径（默认 DSDF_DYNAMIC_POLICIES 或 %s）"
                         % dynamic_policy.DEFAULT_DYNAMIC_POLICIES_FILE)
    args = ap.parse_args()
    if args.env_file:
        _read_env(args.env_file)

    checks: list[tuple[str, bool, str]] = []
    checks.append(("3 analytics_sql-compatible tools + request_scope_ticket",
                   [tool["name"] for tool in server.TOOLS][:3]
                   == ["list_tables", "describe_table", "run_select"]
                   and len(server.TOOLS) == 4, ""))
    checks.append(("no ke-core database client import",
                   "ke_db" not in sys.modules, ""))
    checks.append(("sqlglot available (row filter scope analysis)",
                   bool(SQLGLOT_VERSION),
                   SQLGLOT_VERSION or "缺少 sqlglot：run_select 的必需谓词校验不可用"))
    checks.extend(_security_checks())
    checks.extend(_dynamic_policy_checks(args.dynamic_policies))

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
        checks.extend(_row_filter_predicate_checks(active))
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
