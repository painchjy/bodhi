-- 019_attribution.sql
-- 归因/溯源：事实关系 + 派生指标 operand + 指标到明细的 trace。
-- 幂等；只加表/视图/索引，不迁移旧数据。

BEGIN;

CREATE TABLE IF NOT EXISTS analytics.fact_relation (
    relation_id        text PRIMARY KEY,
    from_fact_id       text NOT NULL REFERENCES analytics.fact(fact_id) ON DELETE CASCADE,
    to_fact_id         text NOT NULL REFERENCES analytics.fact(fact_id) ON DELETE CASCADE,
    relation_type      text NOT NULL DEFAULT 'metric_to_detail'
                       CHECK (relation_type IN
                              ('metric_to_detail', 'detail_to_metric',
                               'rollup_of', 'related')),
    cardinality        text NOT NULL DEFAULT '1:N'
                       CHECK (cardinality IN ('1:1', '1:N', 'N:1', 'N:M')),
    join_keys          jsonb NOT NULL DEFAULT '[]'::jsonb,
    aggregation_note   text NOT NULL DEFAULT '',
    source_scenario_id text REFERENCES analytics.scenario(scenario_id) ON DELETE SET NULL,
    confidence         numeric(4,3) NOT NULL DEFAULT 1.0
                       CHECK (confidence >= 0 AND confidence <= 1),
    status             text NOT NULL DEFAULT 'active'
                       CHECK (status IN ('active', 'inactive')),
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    UNIQUE (from_fact_id, to_fact_id, relation_type),
    CHECK (from_fact_id <> to_fact_id)
);

COMMENT ON TABLE analytics.fact_relation IS
    '事实语义关系：典型为指标事实→明细事实；join_keys 使用 fact_field.code，不含物理表/列。';
COMMENT ON COLUMN analytics.fact_relation.join_keys IS
    '[{"from_field":"metric_date","to_field":"event_date","operator":"="}]';
COMMENT ON COLUMN analytics.fact_relation.aggregation_note IS
    '指标事实到明细事实的聚合口径说明；明细表达式在 metric_trace。';

CREATE TABLE IF NOT EXISTS analytics.derived_metric_operand (
    derived_metric_id text NOT NULL
                      REFERENCES analytics.derived_metric(metric_id) ON DELETE CASCADE,
    ordinal           integer NOT NULL CHECK (ordinal > 0),
    operand_metric_id text NOT NULL,
    operand_kind      text NOT NULL
                      CHECK (operand_kind IN ('base_metric', 'derived_metric')),
    operand_role      text NOT NULL
                      CHECK (operand_role IN
                             ('numerator', 'denominator', 'minuend',
                              'subtrahend', 'factor', 'other')),
    coefficient       numeric NOT NULL DEFAULT 1,
    expression_piece  text NOT NULL DEFAULT '',
    PRIMARY KEY (derived_metric_id, ordinal),
    UNIQUE (derived_metric_id, operand_kind, operand_metric_id, operand_role)
);

COMMENT ON TABLE analytics.derived_metric_operand IS
    '派生指标运算数：分子/分母/因子等；operand_metric_id 由工具按 kind 校验，不建跨表 FK。';

CREATE TABLE IF NOT EXISTS analytics.metric_trace (
    trace_id               text PRIMARY KEY,
    metric_id              text NOT NULL,
    metric_kind            text NOT NULL
                           CHECK (metric_kind IN ('base_metric', 'derived_metric')),
    fact_id                text REFERENCES analytics.fact(fact_id) ON DELETE CASCADE,
    relation_id            text REFERENCES analytics.fact_relation(relation_id) ON DELETE CASCADE,
    detail_fact_id         text REFERENCES analytics.fact(fact_id) ON DELETE CASCADE,
    field_id               text REFERENCES analytics.fact_field(field_id) ON DELETE SET NULL,
    detail_field_id        text REFERENCES analytics.fact_field(field_id) ON DELETE SET NULL,
    operand_metric_id      text,
    operand_kind           text CHECK (operand_kind IN ('base_metric', 'derived_metric')),
    aggregation_expression text NOT NULL DEFAULT '',
    scenario_id            text REFERENCES analytics.scenario(scenario_id) ON DELETE SET NULL,
    path                   jsonb NOT NULL DEFAULT '[]'::jsonb,
    confidence             numeric(4,3) NOT NULL DEFAULT 1.0
                           CHECK (confidence >= 0 AND confidence <= 1),
    status                 text NOT NULL DEFAULT 'active'
                       CHECK (status IN ('active', 'inactive')),
    created_at             timestamptz NOT NULL DEFAULT now(),
    updated_at             timestamptz NOT NULL DEFAULT now(),
    UNIQUE (metric_id, metric_kind, relation_id, detail_field_id,
            aggregation_expression)
);

COMMENT ON TABLE analytics.metric_trace IS
    '指标到指标事实/关系/明细事实/字段的一条可执行溯源路径；path 仅供页面/审计。';
COMMENT ON COLUMN analytics.metric_trace.aggregation_expression IS
    '明细侧聚合表达式，如 count(*), avg(duration_ms), sum(result_chars)；不含物理表名。';
COMMENT ON COLUMN analytics.metric_trace.path IS
    '有序节点数组：metric→fact→relation→detail_fact→detail_field。';

CREATE INDEX IF NOT EXISTS ix_fact_relation_from
    ON analytics.fact_relation(from_fact_id);
CREATE INDEX IF NOT EXISTS ix_fact_relation_to
    ON analytics.fact_relation(to_fact_id);
CREATE INDEX IF NOT EXISTS ix_metric_trace_metric
    ON analytics.metric_trace(metric_id, metric_kind);
CREATE INDEX IF NOT EXISTS ix_metric_trace_fact
    ON analytics.metric_trace(fact_id);
CREATE INDEX IF NOT EXISTS ix_metric_trace_relation
    ON analytics.metric_trace(relation_id);

DROP TRIGGER IF EXISTS trg_fact_relation_updated ON analytics.fact_relation;
CREATE TRIGGER trg_fact_relation_updated
    BEFORE UPDATE ON analytics.fact_relation
    FOR EACH ROW EXECUTE FUNCTION analytics.touch_updated_at();
DROP TRIGGER IF EXISTS trg_metric_trace_updated ON analytics.metric_trace;
CREATE TRIGGER trg_metric_trace_updated
    BEFORE UPDATE ON analytics.metric_trace
    FOR EACH ROW EXECUTE FUNCTION analytics.touch_updated_at();

DROP VIEW IF EXISTS analytics.v_fact_relation CASCADE;
CREATE VIEW analytics.v_fact_relation AS
SELECT r.relation_id, r.from_fact_id, ff.code AS from_fact_code,
       ff.name AS from_fact_name, r.to_fact_id, df.code AS to_fact_code,
       df.name AS to_fact_name, r.relation_type, r.cardinality,
       r.join_keys, r.aggregation_note, r.source_scenario_id,
       r.confidence, r.status
  FROM analytics.fact_relation r
  JOIN analytics.fact ff ON ff.fact_id = r.from_fact_id
  JOIN analytics.fact df ON df.fact_id = r.to_fact_id;

DROP VIEW IF EXISTS analytics.v_metric_trace CASCADE;
CREATE VIEW analytics.v_metric_trace AS
SELECT t.trace_id, t.metric_id, t.metric_kind,
       COALESCE(bm.name, dm.name) AS metric_name,
       COALESCE(bm.code, dm.code) AS metric_code,
       t.fact_id, mf.code AS fact_code, mf.name AS fact_name,
       t.relation_id, r.relation_type, r.cardinality, r.join_keys,
       t.detail_fact_id, df.code AS detail_fact_code,
       df.name AS detail_fact_name,
       t.field_id, ff.code AS field_code,
       t.detail_field_id, dff.code AS detail_field_code,
       t.operand_metric_id, t.operand_kind,
       t.aggregation_expression, t.scenario_id, t.path,
       t.confidence, t.status
  FROM analytics.metric_trace t
  LEFT JOIN analytics.base_metric bm
    ON t.metric_kind = 'base_metric' AND bm.metric_id = t.metric_id
  LEFT JOIN analytics.derived_metric dm
    ON t.metric_kind = 'derived_metric' AND dm.metric_id = t.metric_id
  LEFT JOIN analytics.fact mf ON mf.fact_id = t.fact_id
  LEFT JOIN analytics.fact df ON df.fact_id = t.detail_fact_id
  LEFT JOIN analytics.fact_relation r ON r.relation_id = t.relation_id
  LEFT JOIN analytics.fact_field ff ON ff.field_id = t.field_id
  LEFT JOIN analytics.fact_field dff ON dff.field_id = t.detail_field_id;

COMMIT;
