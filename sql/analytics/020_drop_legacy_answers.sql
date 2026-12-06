-- 020_drop_legacy_answers.sql
-- 旧场景 sql_semantics.answers 已废弃：plan 只读 field_comments；
-- 这里做幂等清理，保留 version/definitions/field_comments 等其它键。
BEGIN;

UPDATE analytics.scenario
   SET sql_semantics = sql_semantics - 'answers'
 WHERE sql_semantics ? 'answers';

COMMIT;
