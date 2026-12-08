-- 021_kb_projection.sql
-- fact / dimension ↔ 知识库 多对多投影关系（2026-12-08 用户口径）。
--
-- 为什么要有这张表
-- ----------------
-- 过去页面投影只认一个 `kb_id`：每次同步都靠调用方逐个手填，事实/维度无法同时存在于
-- 多个知识库。现在把「对象属于哪些 KB」沉淀成配置真源：
--   * fact / dimension 可以投影到多个 KB，同步时按本表 fanout；
--   * scenario 不进入多 KB 自动投影（只写调用方显式指定的目标 KB），
--     所以 object_type 只允许 fact / dimension，不给 scenario 留位。
--
-- 幂等性
-- ------
-- 表 / 索引 / 触发器全部 IF NOT EXISTS；回填 ON CONFLICT DO NOTHING，
-- 已存在的关系（包括手工停用为 inactive 的）不会被覆盖或复活。
-- 单独执行 021 也能跑：touch_updated_at() 用 CREATE OR REPLACE 兜底。
--
-- 回填来源
-- --------
-- 现有 wiki 页 slug：`analytics/fact/<code>` / `analytics/dimension/<code>`；
-- 用 fact.code / dimension.code 映射到内部 ID（fact_id / dimension_id）。
-- wiki_pages 不存在（只装了 analytics schema 的库）时跳过回填，不报错。

BEGIN;

CREATE SCHEMA IF NOT EXISTS analytics;

CREATE OR REPLACE FUNCTION analytics.touch_updated_at()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    NEW.updated_at = now();
    RETURN NEW;
END;
$$;

CREATE TABLE IF NOT EXISTS analytics.kb_projection (
    kb_id       text NOT NULL,
    object_type text NOT NULL
                CHECK (object_type IN ('fact', 'dimension')),
    object_id   text NOT NULL,
    status      text NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'inactive')),
    source      text NOT NULL DEFAULT 'manual'
                CHECK (source IN ('manual', 'backfill', 'sync')),
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (kb_id, object_type, object_id)
);

COMMENT ON TABLE analytics.kb_projection IS
    '事实/维度与知识库的多对多投影关系（kb_id=WeKnora knowledge_bases.id）；scenario 不入本表，只写显式目标 KB。';
COMMENT ON COLUMN analytics.kb_projection.object_id IS
    'fact.fact_id 或 dimension.dimension_id（按 object_type 解释，不建跨表 FK）。';
COMMENT ON COLUMN analytics.kb_projection.source IS
    '关系来源：manual=接口登记，backfill=021 从 wiki_pages 回填，sync=页面同步时自动登记。';

CREATE INDEX IF NOT EXISTS ix_kb_projection_object
    ON analytics.kb_projection(object_type, object_id);

DROP TRIGGER IF EXISTS trg_kb_projection_updated ON analytics.kb_projection;
CREATE TRIGGER trg_kb_projection_updated BEFORE UPDATE ON analytics.kb_projection
FOR EACH ROW EXECUTE FUNCTION analytics.touch_updated_at();

-- ------------------------------------------------------------
-- 回填：wiki_pages 里已存在的 analytics/fact|dimension/<code> → 关系行
-- ------------------------------------------------------------
DO $$
DECLARE
    has_deleted   boolean := false;
    not_deleted   text := '';
    stmt          text;
    fact_rows     integer := 0;
    dimension_rows integer := 0;
BEGIN
    IF to_regclass('wiki_pages') IS NULL THEN
        RAISE NOTICE '021: wiki_pages 不存在，跳过 KB 投影回填';
        RETURN;
    END IF;

    SELECT EXISTS (
        SELECT 1
          FROM information_schema.columns c
         WHERE c.table_name = 'wiki_pages'
           AND c.column_name = 'deleted_at'
           AND c.table_schema::text = ANY (current_schemas(false)::text[])
    ) INTO has_deleted;
    IF has_deleted THEN
        not_deleted := ' AND wp.deleted_at IS NULL';
    END IF;

    stmt := 'INSERT INTO analytics.kb_projection '
         || '(kb_id, object_type, object_id, status, source) '
         || 'SELECT DISTINCT wp.knowledge_base_id::text, ''fact'', f.fact_id, '
         || '''active'', ''backfill'' '
         || '  FROM wiki_pages wp '
         || '  JOIN analytics.fact f ON (''analytics/fact/'' || f.code) = wp.slug '
         || ' WHERE wp.knowledge_base_id IS NOT NULL' || not_deleted
         || ' ON CONFLICT (kb_id, object_type, object_id) DO NOTHING';
    EXECUTE stmt;
    GET DIAGNOSTICS fact_rows = ROW_COUNT;

    stmt := 'INSERT INTO analytics.kb_projection '
         || '(kb_id, object_type, object_id, status, source) '
         || 'SELECT DISTINCT wp.knowledge_base_id::text, ''dimension'', d.dimension_id, '
         || '''active'', ''backfill'' '
         || '  FROM wiki_pages wp '
         || '  JOIN analytics.dimension d ON (''analytics/dimension/'' || d.code) = wp.slug '
         || ' WHERE wp.knowledge_base_id IS NOT NULL' || not_deleted
         || ' ON CONFLICT (kb_id, object_type, object_id) DO NOTHING';
    EXECUTE stmt;
    GET DIAGNOSTICS dimension_rows = ROW_COUNT;

    RAISE NOTICE '021: KB 投影回填完成（fact=% dimension=%）', fact_rows, dimension_rows;
END
$$;

COMMIT;
