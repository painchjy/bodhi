#!/usr/bin/env python3
"""analytics fact/dimension ↔ KB 多对多投影 · 回归（静态 + 假 DB，不连库）。

验证：
1. 021 迁移幂等（IF NOT EXISTS / ON CONFLICT DO NOTHING）并从 wiki_pages 回填
   `analytics/fact/<code>`、`analytics/dimension/<code>`，scenario 不入表；
2. 按对象查 KB IDs、upsert 关系（ON CONFLICT DO UPDATE）可重复执行；
3. sync_pages_affected 按关系表自动 fanout；旧 kb_id 参数仍兼容；
4. scenario 只写显式目标 KB，缺 kb_id 时跳过并给 warning；
5. service 页随每个目标 KB 同步；图边按 KB 落地页过滤。

跑法：`python3 tests/test_analytics_projection.py`
"""
import os
import sys
from contextlib import contextmanager

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _helpers as H  # noqa: E402

KE_CORE = os.path.join(H.REPO, "tools", "ke-core")
if KE_CORE not in sys.path:
    sys.path.insert(0, KE_CORE)

import ke_analytics  # noqa: E402
import ke_pages  # noqa: E402

SQL_DIR = os.path.join(H.REPO, "sql", "analytics")
MIGRATION = os.path.join(SQL_DIR, "021_kb_projection.sql")


@contextmanager
def patch(target, name, value):
    old = getattr(target, name)
    setattr(target, name, value)
    try:
        yield
    finally:
        setattr(target, name, old)


def _fact_spec(_fid="fact_a"):
    return {"fact_id": "fact_a", "code": "a", "name": "AFact", "grain": "k",
            "description": "d", "base_metrics": [], "derived_metrics": [],
            "fact_fields": [], "dimensions": [], "mapping_services": [],
            "mapping_object_type": "fact", "mapping_object_id": "fact_a"}


def _scenario_spec(_sid="sc_a"):
    return {"scenario_id": "sc_a", "name": "AScenario", "description": "d",
            "database_type": "postgresql", "source_locator": "page:x",
            "source_sql": "select 1", "sql_semantics": {}, "joins": [],
            "filters": [], "facts": [], "common_services": [],
            "service_id": "svc_x", "service_name": "svc", "status": "active"}


class FakeDB:
    """记录 psql / psql_csv 调用；返回预置行或抛错。"""

    def __init__(self, rows=None, error=""):
        self.csv_sql = []
        self.psql_sql = []
        self.rows = rows or []
        self.error = error

    def psql_csv(self, sql):
        self.csv_sql.append(sql)
        if self.error:
            raise RuntimeError(self.error)
        return list(self.rows)

    def psql(self, sql, stdin=False):
        self.psql_sql.append(sql)
        return ""


def _expect(checks, name, fn):
    try:
        ok, detail = fn()
        checks[name] = bool(ok)
        if not ok and detail:
            print("    · %s: %s" % (name, detail))
    except Exception as exc:  # noqa: BLE001
        checks[name] = False
        print("    · %s: %s: %s" % (name, type(exc).__name__, str(exc)[:300]))


def main() -> int:
    checks = {}
    sql_text = H.read(MIGRATION) if os.path.exists(MIGRATION) else ""

    # ---------- 1. 迁移：幂等 + 回填口径 ----------
    _expect(checks, "021 幂等建表/索引/触发器", lambda: (
        all(x in sql_text for x in (
            "CREATE TABLE IF NOT EXISTS analytics.kb_projection",
            "PRIMARY KEY (kb_id, object_type, object_id)",
            "CREATE INDEX IF NOT EXISTS ix_kb_projection_object",
            "DROP TRIGGER IF EXISTS trg_kb_projection_updated",
            "CREATE OR REPLACE FUNCTION analytics.touch_updated_at()",
        )), ""))
    _expect(checks, "021 回填 wiki_pages → code 映射 ID（幂等）", lambda: (
        all(x in sql_text for x in (
            "''analytics/fact/'' || f.code",
            "''analytics/dimension/'' || d.code",
            "wp.knowledge_base_id::text",
            "ON CONFLICT (kb_id, object_type, object_id) DO NOTHING",
            "to_regclass('wiki_pages')",
        )), ""))
    _expect(checks, "021 不登记 scenario 关系", lambda: (
        "'scenario'" not in sql_text
        and "INSERT INTO analytics.kb_projection" in sql_text, ""))

    # ---------- 2. 按对象查 KB IDs ----------
    def _lookup():
        fake = FakeDB(rows=[
            {"object_id": "fact_a", "kb_id": "kb2"},
            {"object_id": "fact_a", "kb_id": "kb1"},
            {"object_id": "fact_a", "kb_id": "kb1"},
        ])
        with patch(ke_analytics.ke_db, "psql_csv", fake.psql_csv):
            got = ke_analytics.kb_ids_for_object("fact", "agent_tool_call")
        sql = fake.csv_sql[0]
        ok = (got == ["kb1", "kb2"]
              and "analytics.kb_projection" in sql
              and "FROM analytics.fact" in sql
              and "LEFT JOIN analytics.kb_projection" in sql
              and "p.status='active'" in sql
              and "'agent_tool_call'" in sql)
        return ok, "got=%s sql=%s" % (got, sql[:160])
    _expect(checks, "kb_ids_for_object 去重排序 + active 过滤", _lookup)

    def _lookup_scenario():
        fake = FakeDB(rows=[{"object_id": "sc", "kb_id": "kb1"}])
        with patch(ke_analytics.ke_db, "psql_csv", fake.psql_csv):
            got = ke_analytics.kb_ids_for_object("scenario", "sc")
        return got == [] and not fake.csv_sql, "got=%s" % (got,)
    _expect(checks, "kb_ids_for_object 不接受 scenario", _lookup_scenario)

    def _lookup_inactive():
        fake = FakeDB(rows=[{"object_id": "dim_a", "kb_id": "kb1"}])
        with patch(ke_analytics.ke_db, "psql_csv", fake.psql_csv):
            ke_analytics.kb_ids_for_object("dimension", "dim_a",
                                           include_inactive=True)
        return "p.status='active'" not in fake.csv_sql[0], ""
    _expect(checks, "include_inactive 去掉状态过滤", _lookup_inactive)

    def _lookup_ambiguous():
        fake = FakeDB(rows=[{"object_id": "fact_a", "kb_id": ""},
                            {"object_id": "fact_b", "kb_id": ""}])
        with patch(ke_analytics.ke_db, "psql_csv", fake.psql_csv):
            got = ke_analytics.kb_ids_for_object("fact", "x")
        return got == [], "got=%s" % (got,)
    _expect(checks, "ID/code 命中多对象时不猜（返回空）", _lookup_ambiguous)

    # ---------- 3. upsert 投影关系 ----------
    def _upsert():
        fake = FakeDB(rows=[{"object_id": "fact_a", "object_code": "a"}])
        with patch(ke_analytics.ke_db, "psql_csv", fake.psql_csv), \
                patch(ke_analytics.ke_db, "psql", fake.psql):
            dry = ke_analytics.upsert_kb_projection(
                "fact", "a", ["kb1", "kb1", "kb2"], dry_run=True)
            wet = ke_analytics.upsert_kb_projection(
                "fact", "a", ["kb1", "kb1", "kb2"], dry_run=False)
        ok = (dry["kb_ids"] == ["kb1", "kb2"]
              and dry["sql"] == wet["sql"]
              and "ON CONFLICT (kb_id, object_type, object_id) DO UPDATE"
                  in wet["sql"]
              and wet["applied"] is True and dry["applied"] is False
              and len(fake.psql_sql) == 1)
        return ok, "dry=%s wet_applied=%s psql=%d" % (
            dry["kb_ids"], wet["applied"], len(fake.psql_sql))
    _expect(checks, "upsert 关系 dry_run 只回执 SQL / 写入幂等", _upsert)

    def _upsert_guards():
        fake = FakeDB(rows=[])
        with patch(ke_analytics.ke_db, "psql_csv", fake.psql_csv), \
                patch(ke_analytics.ke_db, "psql", fake.psql):
            bad_type = ke_analytics.upsert_kb_projection(
                "scenario", "sc", ["kb1"], dry_run=False)
            bad_status = ke_analytics.upsert_kb_projection(
                "fact", "a", ["kb1"], status="paused")
            bad_source = ke_analytics.upsert_kb_projection(
                "fact", "a", ["kb1"], source="guess")
            no_kb = ke_analytics.upsert_kb_projection("fact", "a", [])
            unknown = ke_analytics.upsert_kb_projection(
                "fact", "nope", ["kb1"], dry_run=False)
        ok = (bad_type["error"] == "invalid_object_type"
              and bad_status["error"] == "invalid_status"
              and bad_source["error"] == "invalid_source"
              and no_kb["error"] == "kb_ids_required"
              and unknown["error"] == "unknown_object"
              and not fake.psql_sql)
        return ok, "type=%s status=%s source=%s kb=%s unknown=%s" % (
            bad_type.get("error"), bad_status.get("error"),
            bad_source.get("error"), no_kb.get("error"), unknown.get("error"))
    _expect(checks, "upsert 拒绝 scenario/非法参数/未知对象", _upsert_guards)

    # ---------- 4. 目标 KB 规划 ----------
    def _targets():
        rows = {
            ("fact", "fact_a"): {"object_id": "fact_a",
                                 "kb_ids": ["kb1", "kb2"]},
            ("dimension", "dim_a"): {"object_id": "dim_a", "kb_ids": ["kb1"]},
        }
        with patch(ke_analytics, "_projection_lookup",
                   lambda kind, oid, include_inactive=False: rows[(kind, oid)]):
            plan = ke_analytics._projection_targets(
                {"fact": ["fact_a"], "dimension": ["dim_a"],
                 "scenario": ["sc_a"], "service": ["svc_x"]},
                explicit_kb="kbA", register=True)
        targets = plan["targets"]
        ok = (sorted(targets) == ["kb1", "kb2", "kbA"]
              and targets["kb1"]["fact"] == ["fact_a"]
              and targets["kb1"]["dimension"] == ["dim_a"]
              and targets["kb2"]["fact"] == ["fact_a"]
              and "scenario" not in targets["kb1"]
              and targets["kbA"]["scenario"] == ["sc_a"]
              and all("service" in targets[kb] for kb in targets)
              and {r[:2] for r in plan["registrations"]} ==
                  {("kbA", "fact"), ("kbA", "dimension")}
              and plan["warnings"] == [])
        return ok, "targets=%s reg=%s warn=%s" % (
            targets, plan["registrations"], plan["warnings"])
    _expect(checks, "fact/dimension fanout 全部关系 KB；scenario 只认显式",
            _targets)

    def _targets_canonical():
        with patch(ke_analytics, "_projection_lookup",
                   lambda kind, oid, include_inactive=False:
                   {"object_id": "fact_a", "kb_ids": ["kb1"]}):
            plan = ke_analytics._projection_targets(
                {"fact": ["a"]}, explicit_kb="")
        ok = (plan["targets"].get("kb1", {}).get("fact") == ["fact_a"]
              and plan["warnings"] == [])
        return ok, "targets=%s" % (plan["targets"],)
    _expect(checks, "code/旧 slug 输入归一成 canonical ID 再同步",
            _targets_canonical)

    def _targets_no_explicit():
        with patch(ke_analytics, "_projection_lookup",
                   lambda kind, oid, include_inactive=False:
                   {"object_id": "", "kb_ids": []}):
            plan = ke_analytics._projection_targets(
                {"fact": ["fact_a"], "scenario": ["sc_a"]},
                explicit_kb="", register=True)
        errors = sorted(w["error"] for w in plan["warnings"])
        ok = (not plan["targets"]
              and errors == ["no_projection", "scenario_requires_explicit_kb"]
              and not plan["registrations"])
        return ok, "warnings=%s" % (plan["warnings"],)
    _expect(checks, "缺 kb_id：无关系对象与 scenario 都 warning 不猜",
            _targets_no_explicit)

    def _targets_ambiguous():
        with patch(ke_analytics, "_projection_lookup",
                   lambda kind, oid, include_inactive=False:
                   {"object_id": "", "kb_ids": [], "ambiguous": True}):
            plan = ke_analytics._projection_targets(
                {"fact": ["x"]}, explicit_kb="kbA")
        ok = (not plan["targets"]
              and plan["warnings"][0]["error"] == "ambiguous_object"
              and not plan["registrations"])
        return ok, "plan=%s" % (plan,)
    _expect(checks, "歧义对象不同步也不登记", _targets_ambiguous)

    def _targets_lookup_failure():
        def boom(*_a, **_k):
            raise RuntimeError('relation "kb_projection" does not exist')
        with patch(ke_analytics, "_projection_lookup", boom):
            plan = ke_analytics._projection_targets(
                {"fact": ["fact_a"]}, explicit_kb="kbA", register=True)
        ok = (plan["targets"] == {"kbA": {"fact": ["fact_a"]}}
              and plan["warnings"][0]["error"] == "projection_lookup_failed"
              and plan["registrations"] == [("kbA", "fact", "fact_a")])
        return ok, "plan=%s" % (plan,)
    _expect(checks, "迁移未执行时退回显式 kb_id + 自动登记",
            _targets_lookup_failure)

    # ---------- 5. sync_pages_affected fanout ----------
    def _sync_fanout():
        batches = []
        folders = []
        cleaned = []

        def fake_batch(kb_id, specs, **kwargs):
            batches.append({"kb_id": kb_id,
                            "slugs": [p["slug"] for p in specs]})
            return {"pages": [{"slug": p["slug"], "applied": True}
                              for p in specs], "errors": []}

        rows = {
            ("fact", "fact_a"): {"object_id": "fact_a",
                                 "kb_ids": ["kb1", "kb2"]},
        }
        fake = FakeDB(rows=[])
        with patch(ke_analytics.ke_db, "psql_csv", fake.psql_csv), \
                patch(ke_analytics.ke_db, "psql", fake.psql), \
                patch(ke_analytics, "fact_spec", _fact_spec), \
                patch(ke_analytics, "scenario_spec", _scenario_spec), \
                patch(ke_analytics, "list_active_services", lambda: []), \
                patch(ke_analytics, "_semantic_edges", lambda: []), \
                patch(ke_analytics, "_delete_analytics_edges",
                      lambda kb: cleaned.append(kb)), \
                patch(ke_analytics, "_projection_lookup",
                      lambda kind, oid, include_inactive=False: rows[(kind, oid)]), \
                patch(ke_pages, "write_knowledge_batch", fake_batch), \
                patch(ke_pages, "sync_folders", lambda kb: folders.append(kb)):
            out = ke_analytics.sync_pages_affected(
                "kbA", {"fact": ["fact_a"], "scenario": ["sc_a"]},
                dry_run=False)
        by_kb = {b["kb_id"]: b["slugs"] for b in batches}
        ok = (out["kb_ids"] == ["kb1", "kb2", "kbA"]
              and by_kb.get("kb1") == ["analytics/fact/a"]
              and by_kb.get("kb2") == ["analytics/fact/a"]
              and by_kb.get("kbA") == ["analytics/fact/a",
                                       "analytics/scenario/sc_a"]
              and out["written"] == 4
              and len(fake.psql_sql) == 1
              and "('kbA', 'fact', 'fact_a', 'active', 'sync')"
                  in fake.psql_sql[0]
              and sorted(folders) == ["kb1", "kb2", "kbA"]
              and sorted(cleaned) == ["kb1", "kb2", "kbA"])
        return ok, "kb_ids=%s by_kb=%s psql=%s" % (
            out.get("kb_ids"), by_kb, fake.psql_sql)
    _expect(checks, "sync_pages_affected 自动 fanout（scenario 只写显式 KB）",
            _sync_fanout)

    def _sync_legacy():
        batches = []
        cleaned = []

        def fake_batch(kb_id, specs, **kwargs):
            batches.append(kb_id)
            return {"pages": [{"slug": p["slug"], "applied": True}
                              for p in specs], "errors": []}

        fake = FakeDB(rows=[])
        with patch(ke_analytics.ke_db, "psql_csv", fake.psql_csv), \
                patch(ke_analytics.ke_db, "psql", fake.psql), \
                patch(ke_analytics, "fact_spec", _fact_spec), \
                patch(ke_analytics, "_semantic_edges", lambda: []), \
                patch(ke_analytics, "_delete_analytics_edges",
                      lambda kb: cleaned.append(kb)), \
                patch(ke_analytics, "_projection_lookup",
                      lambda kind, oid, include_inactive=False:
                      {"object_id": "fact_a", "kb_ids": []}), \
                patch(ke_pages, "write_knowledge_batch", fake_batch), \
                patch(ke_pages, "sync_folders", lambda kb: None):
            out = ke_analytics.sync_pages_affected(
                "kbA", {"fact": ["fact_a"]}, dry_run=False)
        ok = (batches == ["kbA"] and out["kb_ids"] == ["kbA"]
              and out["written"] == 1
              and out["registered"][0]["kb_id"] == "kbA"
              and cleaned == ["kbA"]
              and "('kbA', 'fact', 'fact_a', 'active', 'sync')"
                  in fake.psql_sql[0])
        return ok, "batches=%s reg=%s" % (batches, out.get("registered"))
    _expect(checks, "旧 kb_id 参数仍可用（无关系时单库 + 首次登记）",
            _sync_legacy)

    def _sync_dry_run():
        fake = FakeDB(rows=[])
        with patch(ke_analytics.ke_db, "psql_csv", fake.psql_csv), \
                patch(ke_analytics.ke_db, "psql", fake.psql), \
                patch(ke_analytics, "fact_spec", _fact_spec), \
                patch(ke_analytics, "_projection_lookup",
                      lambda kind, oid, include_inactive=False:
                      {"object_id": "fact_a", "kb_ids": ["kb1"]}):
            out = ke_analytics.sync_pages_affected(
                "kbA", {"fact": ["fact_a"]}, dry_run=True)
        registered_kbs = [r["kb_id"] for r in out["registered"]]
        ok = (out["kb_ids"] == ["kb1", "kbA"] and out["written"] == 0
              and not fake.psql_sql
              and registered_kbs == ["kbA"]
              and len(out["results"]) == 2
              and all(r.get("dry_run") is True for r in out["registered"])
              and all(r["receipt"]["dry_run"] is True for r in out["results"]))
        return ok, "out=%s" % (out,)
    _expect(checks, "dry_run 不写页面/不登记关系但回执目标 KB", _sync_dry_run)

    # ---------- 6. sync_projection 自动入口 ----------
    def _auto_entry():
        seen = []

        def fake_sync(kb_id="", objects=None, **kwargs):
            seen.append({"kb_id": kb_id, "objects": objects})
            return {"ok": True, "kb_id": kb_id, "results": []}

        ids = {"fact": ["fact_a"], "dimension": ["dim_a"],
               "scenario": ["sc_a"]}
        with patch(ke_analytics, "list_ids", lambda kind: ids.get(kind, [])), \
                patch(ke_analytics, "sync_pages_affected", fake_sync):
            no_kb = ke_analytics.sync_projection(dry_run=True)
            with_kb = ke_analytics.sync_projection(
                kb_id="kbA", kind="all", dry_run=True)
        ok = (no_kb["entry"] == "sync_projection"
              and with_kb["entry"] == "sync_projection"
              and set(seen[0]["objects"]) == {"fact", "dimension", "service"}
              and "scenario" in seen[1]["objects"]
              and seen[0]["kb_id"] == "" and seen[1]["kb_id"] == "kbA")
        return ok, "calls=%s" % (seen,)
    _expect(checks, "sync_projection 是免 kb_id 的自动入口（跳过 scenario）",
            _auto_entry)

    # ---------- 7. 图边按 KB 过滤 ----------
    def _edges():
        all_edges = [
            ("analytics/fact/a", "analytics:factUsesDimension",
             "analytics/dimension/da"),
            ("analytics/fact/a", "analytics:objectUsesMcpService",
             "agent/mcpservice/svc"),
            ("analytics/fact/b", "analytics:factUsesDimension",
             "analytics/dimension/da"),
        ]

        def fake_csv(sql):
            if "wiki_pages" in sql:
                return [{"slug": "analytics/fact/a"},
                        {"slug": "analytics/dimension/da"}]
            return [{"slug": ""}]

        with patch(ke_analytics, "_semantic_edges", lambda: list(all_edges)), \
                patch(ke_analytics.ke_db, "psql_csv", fake_csv):
            for_kb1 = ke_analytics._semantic_edges_for_kb("kb1")
        return for_kb1 == [all_edges[0]], "for_kb1=%s" % (for_kb1,)
    _expect(checks, "语义边只保留两端都落地的页", _edges)

    def _edge_sql_guard():
        fake = FakeDB(rows=[])
        with patch(ke_analytics.ke_db, "psql_csv", fake.psql_csv):
            ke_analytics._kb_analytics_slugs("kb1")
        sql = fake.csv_sql[0]
        ok = ("knowledge_base_id='kb1'" in sql
              and "slug LIKE 'analytics/%'" in sql
              and "agent/mcpservice" in sql
              and "deleted_at IS NULL" in sql)
        return ok, sql
    _expect(checks, "页面 slug 过滤只取 analytics/service 页", _edge_sql_guard)

    def _edge_cleanup():
        calls = []

        def fake_query(cypher, params=None):
            calls.append((cypher, params))
            return []

        import ke_neo4j  # noqa: PLC0415
        with patch(ke_neo4j, "query", fake_query):
            ke_analytics._delete_analytics_edges("kb1")
        ok = (len(calls) == len(ke_analytics.ANALYTICS_REL_TYPES)
              and all(c[1].get("kb") == "kb1" for c in calls)
              and any("analytics:factRelation" in c[0] for c in calls)
              and "analytics:factRelation" in ke_analytics.ANALYTICS_REL_TYPES)
        return ok, "calls=%d" % len(calls)
    _expect(checks, "重建边覆盖 factRelation（不残留）", _edge_cleanup)

    # ---------- 8. list_kb_objects ----------
    def _kb_objects():
        fake = FakeDB(rows=[
            {"object_type": "fact", "object_id": "fact_a", "object_code": "a",
             "object_name": "AFact", "source": "backfill"},
            {"object_type": "dimension", "object_id": "dim_a",
             "object_code": "da", "object_name": "ADim", "source": "manual"},
        ])
        with patch(ke_analytics.ke_db, "psql_csv", fake.psql_csv):
            out = ke_analytics.list_kb_objects("kb1")
            empty = ke_analytics.list_kb_objects("")
        sql = fake.csv_sql[0]
        ok = (out["count"] == 2 and len(out["fact"]) == 1
              and len(out["dimension"]) == 1
              and "p.status='active'" in sql
              and "LEFT JOIN analytics.fact" in sql
              and "LEFT JOIN analytics.dimension" in sql
              and empty["count"] == 0 and not empty["fact"])
        return ok, "out=%s" % (out,)
    _expect(checks, "list_kb_objects 按 KB 列投影对象", _kb_objects)

    return H.report(checks, "KB 投影关系")


if __name__ == "__main__":
    sys.exit(main())
