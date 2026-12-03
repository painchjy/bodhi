-- 018_metric_semantics.sql
-- Ossie 风格的指标/字段语义补强（幂等）。
--
-- 目标：
--   1) 基础指标不再只靠 aggregation 表达口径：增加度量表达式、过滤说明、
--      可加性范围、指标粒度、同义词；
--   2) 事实字段增加语义角色（粒度键/维度键/度量/描述/筛选/时间）、单位、
--      同义词和可空信息；
--   3) 派生指标补充同义词和粒度；
--   4) 指标目录视图同步新列。
--
-- 只加列，不迁移/删除旧数据；事实重建由 scenario_semantic_apply 完成。

BEGIN;

ALTER TABLE analytics.base_metric
    ADD COLUMN IF NOT EXISTS additivity_scope jsonb NOT NULL DEFAULT '{}'::jsonb,
    ADD COLUMN IF NOT EXISTS measure_field_id text,
    ADD COLUMN IF NOT EXISTS measure_expression text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS filter_description text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS metric_grain text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS synonyms jsonb NOT NULL DEFAULT '[]'::jsonb;

COMMENT ON COLUMN analytics.base_metric.measure_field_id IS
    '逻辑度量字段 ID（analytics.fact_field.field_id）；为空时由 measure_expression 表达。';
COMMENT ON COLUMN analytics.base_metric.measure_expression IS
    '聚合前的行级表达式：count(*) 用 *，count(col)/sum(col)/avg(col) 用列或表达式。';
COMMENT ON COLUMN analytics.base_metric.filter_description IS
    'filter_expression 的业务含义；SQL 过滤条件本身仍在 filter_expression。';
COMMENT ON COLUMN analytics.base_metric.additivity_scope IS
    '可加性范围：如 {"additive_over":["..."],"non_additive_over":["..."],"reason":"..."}。';
COMMENT ON COLUMN analytics.base_metric.metric_grain IS
    '指标定义/聚合粒度；用于识别重复列（如轮次 token 在工具调用事实中不可按工具求和）。';
COMMENT ON COLUMN analytics.base_metric.synonyms IS
    '指标同义词/别名 JSON 数组，供 fact_match 与自然语言匹配。';

ALTER TABLE analytics.derived_metric
    ADD COLUMN IF NOT EXISTS metric_grain text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS synonyms jsonb NOT NULL DEFAULT '[]'::jsonb;

COMMENT ON COLUMN analytics.derived_metric.metric_grain IS
    '派生指标定义/聚合粒度。';
COMMENT ON COLUMN analytics.derived_metric.synonyms IS
    '派生指标同义词/别名 JSON 数组。';

ALTER TABLE analytics.fact_field
    ADD COLUMN IF NOT EXISTS semantic_role text NOT NULL DEFAULT 'descriptive',
    ADD COLUMN IF NOT EXISTS unit text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS synonyms jsonb NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS is_nullable boolean NOT NULL DEFAULT true,
    ADD COLUMN IF NOT EXISTS value_domain text NOT NULL DEFAULT '';

COMMENT ON COLUMN analytics.fact_field.semantic_role IS
    '字段语义角色：grain_key=粒度键，dimension_key=维度键，measure=可聚合度量，descriptive=描述字段，filter=筛选字段，timestamp=时间字段。';
COMMENT ON COLUMN analytics.fact_field.unit IS
    '度量/字段单位；非度量字段可为空。';
COMMENT ON COLUMN analytics.fact_field.synonyms IS
    '字段同义词/别名 JSON 数组。';
COMMENT ON COLUMN analytics.fact_field.is_nullable IS
    '物理列是否允许空值。';
COMMENT ON COLUMN analytics.fact_field.value_domain IS
    '值域说明（枚举、范围、格式等）；不是第二个映射。';

-- 旧库可能由手工建表，补约束；新库 001 已有同名 CHECK，DO 块跳过。
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'fact_field_semantic_role_check'
           AND conrelid = 'analytics.fact_field'::regclass
    ) THEN
        ALTER TABLE analytics.fact_field
            ADD CONSTRAINT fact_field_semantic_role_check
            CHECK (semantic_role IN
                   ('grain_key', 'dimension_key', 'measure',
                    'descriptive', 'filter', 'timestamp'));
    END IF;
END $$;

DROP VIEW IF EXISTS analytics.v_metric_catalog CASCADE;
CREATE VIEW analytics.v_metric_catalog AS
SELECT b.fact_id, b.metric_id, b.code, b.name, b.description,
       'base'::text AS metric_kind, b.aggregation AS calculation,
       NULL::text AS expression_language, b.measure_expression AS expression,
       b.filter_expression, b.additivity, b.unit, b.metric_grain,
       b.synonyms, b.sort_order, b.status
  FROM analytics.base_metric b
UNION ALL
SELECT d.fact_id, d.metric_id, d.code, d.name, d.description,
       'derived'::text AS metric_kind, NULL::text AS calculation,
       d.expression_language, d.expression, ''::text AS filter_expression,
       'non_additive'::text AS additivity, d.unit, d.metric_grain,
       d.synonyms, d.sort_order, d.status
  FROM analytics.derived_metric d;

COMMIT;
