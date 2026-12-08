#!/usr/bin/env bash
# diag / analytics 初始化（幂等）：./init-db.sh [diag|analytics|all]
# systemd 模式：直接使用宿主机 psql；不再通过 Docker 镜像执行。
set -euo pipefail
cd "$(dirname "$0")"
COMPONENT="${1:-all}"
case "$COMPONENT" in diag|analytics|all) ;; *) echo "用法：$0 [diag|analytics|all]" >&2; exit 2 ;; esac

if [ -f config/common.env ]; then set -a; . config/common.env; set +a; fi
if [ -f config/diag-init.env ]; then set -a; . config/diag-init.env; set +a; fi
: "${BODHI_DB_HOST:?config/common.env 缺少 BODHI_DB_HOST}"
: "${BODHI_DB_USER:?config/common.env 缺少 BODHI_DB_USER}"
: "${BODHI_DB_NAME:?config/common.env 缺少 BODHI_DB_NAME}"
: "${BODHI_DB_PASSWORD:?config/common.env 缺少 BODHI_DB_PASSWORD}"
BODHI_DB_PORT="${BODHI_DB_PORT:-5432}"
command -v psql >/dev/null || { echo "!! 需要宿主机 psql（postgresql-client）；systemd 模式不再回退 Docker" >&2; exit 1; }

DIAG_SQL=(
  sql/diag/001_schema.sql
  sql/diag/002_tool_dimension_seed.sql
)
ANALYTICS_SQL=(
  sql/analytics/001_schema.sql
  sql/analytics/017_scenario_sql_semantics.sql
  sql/analytics/002_seed.sql
  sql/analytics/005_scenario_diag_seed.sql
  sql/analytics/006_diag_fact_mapping.sql
  sql/analytics/007_diag_metric_seed.sql
  sql/analytics/008_semantic_refactor.sql
  sql/analytics/009_semantic_views.sql
  sql/analytics/010_scenario_fact.sql
  sql/analytics/011_mapping_interface.sql
  sql/analytics/012_fact_table_join.sql
  sql/analytics/013_dimension_table.sql
  sql/analytics/014_semantic_test_scenarios.sql
  sql/analytics/015_golden_semantic_definitions.sql
  sql/analytics/016_analytics_v15.sql
  sql/analytics/018_metric_semantics.sql
  sql/analytics/019_attribution.sql
  sql/analytics/020_drop_legacy_answers.sql
  sql/analytics/021_kb_projection.sql
)

run_sql() {
  local path="$1"
  echo "== apply $path"
  PGPASSWORD="$BODHI_DB_PASSWORD" psql \
    -h "$BODHI_DB_HOST" -p "$BODHI_DB_PORT" -U "$BODHI_DB_USER" -d "$BODHI_DB_NAME" \
    -v ON_ERROR_STOP=1 -f "$path"
}

db_query() {
  PGPASSWORD="$BODHI_DB_PASSWORD" psql \
    -h "$BODHI_DB_HOST" -p "$BODHI_DB_PORT" -U "$BODHI_DB_USER" -d "$BODHI_DB_NAME" \
    -At -v ON_ERROR_STOP=1 -c "$1"
}

# 已有库升级：旧 v1.4 的 fact_table.is_primary 必须先由 016 迁成 role，
# 否则新版 002 seed / 001 索引会先于 016 引用不存在的 role 列而失败。
NEED_V15=0
if [ "$COMPONENT" = "analytics" ] || [ "$COMPONENT" = "all" ]; then
  NEED_V15="$(db_query "SELECT CASE WHEN EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema='analytics' AND table_name='fact_table' AND column_name='is_primary') THEN 1 ELSE 0 END")"
  if [ "$NEED_V15" = "1" ]; then
    echo "== existing analytics v1.4 detected (fact_table.is_primary): apply 016 first"
    run_sql sql/analytics/016_analytics_v15.sql
  fi
fi

if [ "$COMPONENT" = "diag" ] || [ "$COMPONENT" = "all" ]; then
  for f in "${DIAG_SQL[@]}"; do run_sql "$f"; done
fi
if [ "$COMPONENT" = "analytics" ] || [ "$COMPONENT" = "all" ]; then
  for f in "${ANALYTICS_SQL[@]}"; do
    if [ "$NEED_V15" = "1" ] && [ "$f" = "sql/analytics/016_analytics_v15.sql" ]; then
      continue
    fi
    run_sql "$f"
  done
fi
