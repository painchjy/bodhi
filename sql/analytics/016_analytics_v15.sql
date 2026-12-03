-- ============================================================
-- Analytics Schema v1.5（2026-12-03，Stage2A）
--
-- 幂等迁移：可在已升级/未升级库上重复执行。
--   * fact_table.is_primary -> role text NOT NULL DEFAULT 'secondary'
--     CHECK (role IN ('primary','secondary','detail'))；
--     每个事实最多一张 active primary（部分唯一索引）。
--   * 删除 dimension_table.table_role（无代码引用）。
--   * mcp_service.service_name 唯一（平台 id 仍按 name 子查询推导，不落库）。
--   * 删除死字段：base_metric.format、derived_metric.format/dependencies、
--     binding.metadata_hash、field_mapping.note、enum_mapping.physical_label。
--   * 保留 mcp_service.scope/capabilities、binding.tool_name（deprecated）。
--
-- 顺序要求：先执行本迁移，再部署读取 fact_table.role 的代码。
-- ============================================================

BEGIN;

-- ---------- 1. mcp_service.service_name 唯一 ----------
DO $$
DECLARE
    dup text;
BEGIN
    IF to_regclass('analytics.mcp_service') IS NOT NULL
       AND NOT EXISTS (SELECT 1 FROM pg_indexes
                        WHERE schemaname = 'analytics'
                          AND indexname = 'ux_mcp_service_name') THEN
        SELECT string_agg(service_name, ', ' ORDER BY service_name) INTO dup
          FROM (SELECT service_name FROM analytics.mcp_service
                 GROUP BY service_name HAVING count(*) > 1) d;
        IF dup IS NOT NULL THEN
            RAISE EXCEPTION
                'analytics.mcp_service.service_name 存在重复，先人工合并再迁移：%', dup;
        END IF;
    END IF;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS ux_mcp_service_name
    ON analytics.mcp_service(service_name);

-- ---------- 2. fact_table.is_primary -> role ----------
ALTER TABLE analytics.fact_table
    ADD COLUMN IF NOT EXISTS role text NOT NULL DEFAULT 'secondary';

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'analytics'
                  AND table_name = 'fact_table'
                  AND column_name = 'is_primary') THEN
        EXECUTE 'UPDATE analytics.fact_table '
                '   SET role = CASE WHEN is_primary THEN ''primary'' '
                '                   ELSE ''secondary'' END';
    END IF;
END $$;

-- 旧部分唯一索引建立于 is_primary；显式删除，避免依赖列删除顺序。
DROP INDEX IF EXISTS analytics.ux_fact_table_primary;

DO $$
DECLARE
    dup text;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_indexes
                    WHERE schemaname = 'analytics'
                      AND indexname = 'ux_fact_table_primary_role') THEN
        SELECT string_agg(fact_id, ', ' ORDER BY fact_id) INTO dup
          FROM (SELECT fact_id FROM analytics.fact_table
                 WHERE role = 'primary' AND status = 'active'
                 GROUP BY fact_id HAVING count(*) > 1) d;
        IF dup IS NOT NULL THEN
            RAISE EXCEPTION
                'analytics.fact_table 每个事实只能有一张 active primary，重复 fact_id：%', dup;
        END IF;
    END IF;
END $$;

ALTER TABLE analytics.fact_table
    DROP CONSTRAINT IF EXISTS fact_table_role_check;
ALTER TABLE analytics.fact_table
    ADD CONSTRAINT fact_table_role_check
    CHECK (role IN ('primary', 'secondary', 'detail'));

ALTER TABLE analytics.fact_table DROP COLUMN IF EXISTS is_primary;

CREATE UNIQUE INDEX IF NOT EXISTS ux_fact_table_primary_role
    ON analytics.fact_table(fact_id)
 WHERE role = 'primary' AND status = 'active';

COMMENT ON COLUMN analytics.fact_table.role IS
    '表角色：primary=主事实表（每事实最多一张 active）；secondary=参与 JOIN 的副事实表；detail=明细表。';

-- ---------- 3. dimension_table 死字段 ----------
ALTER TABLE analytics.dimension_table DROP COLUMN IF EXISTS table_role;

-- ---------- 4. 删除依赖死字段的视图（列删除前） ----------
DROP VIEW IF EXISTS analytics.v_metric_catalog CASCADE;
DROP VIEW IF EXISTS analytics.v_binding_detail CASCADE;

-- ---------- 5. 死字段 ----------
ALTER TABLE analytics.base_metric    DROP COLUMN IF EXISTS format;
ALTER TABLE analytics.derived_metric DROP COLUMN IF EXISTS format;
ALTER TABLE analytics.derived_metric DROP COLUMN IF EXISTS dependencies;
ALTER TABLE analytics.binding        DROP COLUMN IF EXISTS metadata_hash;
ALTER TABLE analytics.field_mapping  DROP COLUMN IF EXISTS note;
ALTER TABLE analytics.enum_mapping   DROP COLUMN IF EXISTS physical_label;

-- ---------- 6. 重建视图（与 001 一致） ----------
CREATE VIEW analytics.v_metric_catalog AS
SELECT b.fact_id, b.metric_id, b.code, b.name, 'base'::text AS metric_kind,
       b.aggregation AS calculation, NULL::text AS expression_language,
       b.filter_expression AS expression, b.unit, b.sort_order, b.status
  FROM analytics.base_metric b
UNION ALL
SELECT d.fact_id, d.metric_id, d.code, d.name, 'derived'::text AS metric_kind,
       NULL::text AS calculation, d.expression_language, d.expression,
       d.unit, d.sort_order, d.status
  FROM analytics.derived_metric d;

CREATE VIEW analytics.v_binding_detail AS
SELECT b.binding_id, b.object_type, b.object_id, b.service_id, s.service_name,
       s.database_type, b.binding_type, b.tool_name, b.status,
       (SELECT coalesce(jsonb_agg(to_jsonb(m) ORDER BY m.sort_order, m.mapping_id), '[]'::jsonb)
          FROM analytics.field_mapping m
         WHERE m.binding_id = b.binding_id) AS field_mappings,
       (SELECT coalesce(jsonb_agg(to_jsonb(e) ORDER BY e.semantic_id, e.semantic_value), '[]'::jsonb)
          FROM analytics.enum_mapping e
         WHERE e.binding_id = b.binding_id) AS enum_mappings
  FROM analytics.binding b
  JOIN analytics.mcp_service s ON s.service_id = b.service_id;

COMMIT;
