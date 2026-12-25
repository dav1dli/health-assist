-- Assertion checks for src/db/schema/016_device_sync_rebuild.sql. Run as the bootstrap superuser
-- after roles.sql and 001-016. Every check raises on failure (psql ON_ERROR_STOP); all data
-- written here is synthetic and rolled back at the end.

\set QUIET on
\o /dev/null
SET client_min_messages = notice;
BEGIN;

CREATE FUNCTION pg_temp.assert(p_ok BOOLEAN, p_label TEXT) RETURNS void
    LANGUAGE plpgsql AS $$
BEGIN
    IF p_ok IS NOT TRUE THEN
        RAISE EXCEPTION 'CHECK FAILED [%]', p_label;
    END IF;
END $$;

CREATE FUNCTION pg_temp.expect_error(p_role TEXT, p_sql TEXT, p_state TEXT, p_label TEXT) RETURNS void
    LANGUAGE plpgsql AS $$
DECLARE v_state TEXT;
BEGIN
    EXECUTE format('SET ROLE %I', p_role);
    BEGIN
        EXECUTE p_sql;
    EXCEPTION WHEN others THEN
        v_state := SQLSTATE;
    END;
    RESET ROLE;
    IF v_state IS DISTINCT FROM p_state THEN
        RAISE EXCEPTION 'CHECK FAILED [%]: expected SQLSTATE %, got %', p_label, p_state, coalesce(v_state, 'success');
    END IF;
END $$;

-- ---- Grants ----------------------------------------------------------------------------------------
SELECT pg_temp.assert(
    has_table_privilege('health_stats_writer', 'device_sync.rebuild_days', 'SELECT')
    AND has_table_privilege('health_stats_writer', 'device_sync.rebuild_days', 'DELETE')
    AND NOT has_table_privilege('health_stats_writer', 'device_sync.rebuild_days', 'INSERT')
    AND has_function_privilege('health_stats_writer', 'device_sync.import_batch(bigint, jsonb, jsonb, text)', 'EXECUTE')
    AND has_function_privilege('health_stats_writer', 'device_sync.retry_failed()', 'EXECUTE')
    AND NOT has_function_privilege('health_stats_writer', 'device_sync.mark_rebuild_days(bigint[])', 'EXECUTE')
    AND NOT has_function_privilege('health_web_write', 'device_sync.retry_failed()', 'EXECUTE')
    AND NOT has_function_privilege('health_device_ingest', 'device_sync.retry_failed()', 'EXECUTE'),
    'grants');

-- ---- Marks -------------------------------------------------------------------------------------------
INSERT INTO device_sync.connections (subject_key, label, user_id, token_sha256, token_hint, created_by)
VALUES ('default', 'Phone', '0b0e0a0d-0000-4000-8000-00000000c0de', repeat('a', 64), 'abcd', 'test');
INSERT INTO device_sync.batches (connection_id, subject_key, batch_id, reason, line_counts, type_counts, body_gzip,
                                 body_sha256, body_bytes)
SELECT id, 'default', b.batch, 'backfill', '{}', '{}', '\x1f8b'::bytea, repeat(b.hash, 64), 100
  FROM device_sync.connections, (VALUES ('11111111-0000-4000-8000-000000000001'::uuid, 'b'),
                                        ('11111111-0000-4000-8000-000000000002'::uuid, 'c'),
                                        ('11111111-0000-4000-8000-000000000003'::uuid, 'd')) b(batch, hash);
SELECT min(id) AS b1, min(id) + 1 AS b2, min(id) + 2 AS b3 FROM device_sync.batches \gset

SET ROLE health_stats_writer;
SELECT device_sync.import_batch(:b1, $j$[
  {"record_key": "aaaaaaaa-0000-4000-8000-000000000001", "record_hash": "1111111111111111111111111111111111111111111111111111111111111111",
   "type_code": "HKQuantityTypeIdentifierHeartRate", "device_code": "Apple Health", "source_code": "com.example.watch",
   "start_at": "2026-12-01T06:00:00Z", "end_at": "2026-12-01T06:00:00Z", "start_ms": 1796104800000, "end_ms": 1796104800000,
   "payload": {}, "semantic_key": "a000000000000000000000000000000000000000000000000000000000000001",
   "metric": "heart_rate.dynamic", "value_num": "61", "unit": "bpm", "unit_status": "confirmed", "flags": {}},
  {"record_key": "aaaaaaaa-0000-4000-8000-000000000002", "record_hash": "2222222222222222222222222222222222222222222222222222222222222222",
   "type_code": "HKQuantityTypeIdentifierBodyFatPercentage", "device_code": "Apple Health", "source_code": "com.example.scale",
   "start_at": "2026-12-09T06:00:00Z", "end_at": "2026-12-09T06:00:00Z", "start_ms": 1796796000000, "end_ms": 1796796000000,
   "payload": {}, "semantic_key": "a000000000000000000000000000000000000000000000000000000000000002",
   "metric": "body_composition.fat_percentage", "value_num": "20", "unit": "%", "unit_status": "confirmed", "flags": {}}
]$j$::jsonb, '[]'::jsonb, 'worker:test') AS first \gset
SELECT pg_temp.assert((SELECT array_agg(target || ' ' || day ORDER BY day) FROM device_sync.rebuild_days)
                      = ARRAY['heart_rate 2026-11-30', 'heart_rate 2026-12-01', 'heart_rate 2026-12-02'],
                      'the day of a new observation and its neighbours are marked; underived metrics are not');
DELETE FROM device_sync.rebuild_days;
SELECT device_sync.import_batch(:b2, '[]', '["a000000000000000000000000000000000000000000000000000000000000001"]',
                                'worker:test') AS second \gset
SELECT pg_temp.assert((SELECT count(*) FROM device_sync.rebuild_days WHERE target = 'heart_rate') = 3,
                      'a deletion marks its days');
SELECT device_sync.fail_batch(:b3, 'invalid_batch', 'worker:test') AS failed \gset
SELECT pg_temp.assert(device_sync.retry_failed() = 1 AND device_sync.retry_failed() = 0, 'failed batches count as new again');
RESET ROLE;
SELECT pg_temp.assert((SELECT count(*) FROM device_sync.batch_imports) = 2, 'imported batches stay imported');

-- ---- Job metric -----------------------------------------------------------------------------------------
SET ROLE health_web_write;
SELECT pg_temp.assert((ops.request_job('00000000-0000-4000-8000-000000000016', 'refresh_wellbeing', 'default',
                                       '{"metric": "activity"}', 'local:test', 'synthetic check')).params ->> 'metric' = 'activity',
                      'activity refresh request');
RESET ROLE;
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT ops.request_job(gen_random_uuid(), 'refresh_wellbeing', 'default', '{"metric":"steps"}', 'local:test', 'synthetic check')$q$,
    '22023', 'unknown refresh metric');

ROLLBACK;

\echo 'ALL 016 CHECKS PASSED'
