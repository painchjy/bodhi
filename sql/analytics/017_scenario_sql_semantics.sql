-- ============================================================
-- 017 scenario.semantic_json -> sql_semantics（2026-12-03，Stage2A）
--
-- 与页面属性 analytics:sqlSemantics 对齐；DB 列统一 snake_case。
-- 幂等：
--   * 旧列存在、新列不存在 -> RENAME；
--   * 新旧列同时存在（001 已先补新列）-> 旧值非空且新值为空时回填，再删旧列；
--   * 两列都不存在 -> ADD；
--   * 重复执行不改变数据。
-- 重建 v_scenario_detail，保证视图不再引用旧列名。
-- ============================================================

BEGIN;

DROP VIEW IF EXISTS analytics.v_scenario_detail CASCADE;

DO $$
DECLARE
    has_old boolean;
    has_new boolean;
BEGIN
    IF to_regclass('analytics.scenario') IS NULL THEN
        RETURN;
    END IF;
    SELECT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_schema = 'analytics'
                      AND table_name = 'scenario'
                      AND column_name = 'semantic_json'),
           EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_schema = 'analytics'
                      AND table_name = 'scenario'
                      AND column_name = 'sql_semantics')
      INTO has_old, has_new;

    IF has_old AND NOT has_new THEN
        ALTER TABLE analytics.scenario
            RENAME COLUMN semantic_json TO sql_semantics;
    ELSIF has_old AND has_new THEN
        UPDATE analytics.scenario
           SET sql_semantics = semantic_json
         WHERE (sql_semantics IS NULL OR sql_semantics = '{}'::jsonb)
           AND semantic_json IS NOT NULL
           AND semantic_json <> '{}'::jsonb;
        ALTER TABLE analytics.scenario
            DROP COLUMN semantic_json;
    ELSIF NOT has_old AND NOT has_new THEN
        ALTER TABLE analytics.scenario
            ADD COLUMN sql_semantics jsonb NOT NULL DEFAULT '{}'::jsonb;
    END IF;
END $$;

DO $$
BEGIN
    IF to_regclass('analytics.scenario') IS NOT NULL THEN
        EXECUTE 'COMMENT ON COLUMN analytics.scenario.sql_semantics IS '
                '''完整 SQL 语义定义：{version, answers, definitions}；answers 供 scenario_semantic_plan/apply 直接复用；页面属性为 analytics:sqlSemantics。''';
    END IF;
END $$;

CREATE OR REPLACE VIEW analytics.v_scenario_detail AS
SELECT s.scenario_id, s.name, s.description, s.service_id, sc.service_name,
       sc.database_type, s.source_locator, s.source_sql, s.sql_semantics, s.status,
       (SELECT coalesce(jsonb_agg(to_jsonb(j) ORDER BY j.seq), '[]'::jsonb)
          FROM analytics.scenario_join j
         WHERE j.scenario_id = s.scenario_id) AS joins,
       (SELECT coalesce(jsonb_agg(to_jsonb(x) ORDER BY x.seq), '[]'::jsonb)
          FROM analytics.scenario_filter x
         WHERE x.scenario_id = s.scenario_id) AS filters,
       (SELECT coalesce(jsonb_agg(to_jsonb(f) ORDER BY f.sort_order, f.fact_id), '[]'::jsonb)
          FROM analytics.v_scenario_fact f
         WHERE f.scenario_id = s.scenario_id AND f.status = 'active') AS facts,
       (SELECT coalesce(jsonb_agg(x.service_id ORDER BY x.service_id), '[]'::jsonb)
          FROM (
              SELECT b.service_id
                FROM analytics.scenario_fact sf
                JOIN analytics.binding b
                  ON b.object_type = 'fact' AND b.object_id = sf.fact_id
                 AND b.status = 'active'
               WHERE sf.scenario_id = s.scenario_id AND sf.status = 'active'
               GROUP BY b.service_id
              HAVING count(DISTINCT sf.fact_id) = (
                  SELECT count(*) FROM analytics.scenario_fact z
                   WHERE z.scenario_id = s.scenario_id AND z.status = 'active')
          ) x) AS common_services,
       (s.service_id = ANY (ARRAY(
           SELECT b.service_id
             FROM analytics.scenario_fact sf
             JOIN analytics.binding b
               ON b.object_type = 'fact' AND b.object_id = sf.fact_id
              AND b.status = 'active'
            WHERE sf.scenario_id = s.scenario_id AND sf.status = 'active'
            GROUP BY b.service_id
           HAVING count(DISTINCT sf.fact_id) = (
               SELECT count(*) FROM analytics.scenario_fact z
                WHERE z.scenario_id = s.scenario_id AND z.status = 'active')
       ))) AS has_common_service
  FROM analytics.scenario s
  LEFT JOIN analytics.mcp_service sc ON sc.service_id = s.service_id;

COMMIT;
