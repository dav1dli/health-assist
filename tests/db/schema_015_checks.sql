-- Assertion checks for src/db/schema/015_device_sync_import.sql. Run as the bootstrap superuser
-- after roles.sql and 001-015. Every check raises on failure (psql ON_ERROR_STOP); all data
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

-- ---- Vocabulary, lock, grants --------------------------------------------------------------------
SELECT pg_temp.assert(wellbeing.valid_flags(ARRAY['sessions_from_stages']) AND NOT wellbeing.valid_flags(ARRAY['x']),
                      'flag sessions_from_stages');
SELECT pg_temp.assert(ops.lock_id('device_sync_import') = 72419343, 'lock registered');
SELECT pg_temp.assert((SELECT count(*) FROM pg_constraint WHERE contype = 'c'
                        AND pg_get_constraintdef(oid) LIKE '%ingest_source%apple_health_sync%') = 7,
                      'seven ingest_source checks accept apple_health_sync');
SELECT pg_temp.assert(
    has_function_privilege('health_stats_writer', 'device_sync.import_batch(bigint, jsonb, jsonb, text)', 'EXECUTE')
    AND has_function_privilege('health_stats_writer', 'device_sync.fail_batch(bigint, text, text)', 'EXECUTE')
    AND NOT has_function_privilege('health_web_write', 'device_sync.import_batch(bigint, jsonb, jsonb, text)', 'EXECUTE')
    AND NOT has_function_privilege('health_device_ingest', 'device_sync.import_batch(bigint, jsonb, jsonb, text)', 'EXECUTE')
    AND has_column_privilege('health_stats_writer', 'device_sync.batches', 'body_gzip', 'SELECT')
    AND NOT has_column_privilege('health_stats_writer', 'device_sync.connections', 'token_sha256', 'SELECT')
    AND NOT has_table_privilege('health_stats_writer', 'health.observations', 'INSERT')
    AND NOT has_table_privilege('health_stats_writer', 'device_sync.batch_imports', 'INSERT')
    AND has_table_privilege('health_stats_writer', 'wellbeing.activity_hours', 'DELETE')
    AND has_table_privilege('health_web_read', 'device_sync.batch_imports', 'SELECT')
    AND NOT has_table_privilege('health_agent', 'device_sync.batch_imports', 'SELECT'),
    'grants');

-- ---- A connection and two synthetic batches --------------------------------------------------------
INSERT INTO device_sync.connections (subject_key, label, user_id, token_sha256, token_hint, created_by)
VALUES ('default', 'Phone', '0b0e0a0d-0000-4000-8000-00000000c0de', repeat('a', 64), 'abcd', 'test');
INSERT INTO device_sync.batches (connection_id, subject_key, batch_id, reason, line_counts, type_counts, body_gzip,
                                 body_sha256, body_bytes)
SELECT id, 'default', b.batch, 'backfill', '{}', '{}', '\x1f8b'::bytea, repeat(b.hash, 64), 100
  FROM device_sync.connections, (VALUES ('11111111-0000-4000-8000-000000000001'::uuid, 'b'),
                                        ('11111111-0000-4000-8000-000000000002'::uuid, 'c'),
                                        ('11111111-0000-4000-8000-000000000003'::uuid, 'd')) b(batch, hash);
SELECT min(id) AS b1, min(id) + 1 AS b2, min(id) + 2 AS b3 FROM device_sync.batches \gset

-- Batch 1: heart rate in two sync versions of one measurement, a sleep stage, an unmapped workout.
SET ROLE health_stats_writer;
SELECT device_sync.import_batch(:b1, $j$[
  {"record_key": "aaaaaaaa-0000-4000-8000-000000000001", "record_hash": "1111111111111111111111111111111111111111111111111111111111111111",
   "type_code": "HKQuantityTypeIdentifierHeartRate", "device_code": "Apple Health", "source_code": "com.example.watch",
   "start_at": "2026-12-01T06:00:00Z", "end_at": "2026-12-01T06:00:00Z", "start_ms": 1796104800000, "end_ms": 1796104800000,
   "native_id": "hr-1", "record_version": 1, "payload": {"metadata": {}},
   "semantic_key": "a000000000000000000000000000000000000000000000000000000000000001", "metric": "heart_rate.dynamic",
   "value_num": "61", "unit": "bpm", "raw_unit": "count/min", "unit_status": "confirmed", "flags": {}},
  {"record_key": "aaaaaaaa-0000-4000-8000-000000000002", "record_hash": "2222222222222222222222222222222222222222222222222222222222222222",
   "type_code": "HKQuantityTypeIdentifierHeartRate", "device_code": "Apple Health", "source_code": "com.example.watch",
   "start_at": "2026-12-01T06:00:00Z", "end_at": "2026-12-01T06:00:00Z", "start_ms": 1796104800000, "end_ms": 1796104800000,
   "native_id": "hr-1", "record_version": 2, "payload": {},
   "semantic_key": "a000000000000000000000000000000000000000000000000000000000000002", "metric": "heart_rate.dynamic",
   "value_num": "62", "unit": "bpm", "raw_unit": "count/min", "unit_status": "confirmed", "flags": {}},
  {"record_key": "aaaaaaaa-0000-4000-8000-000000000003", "record_hash": "3333333333333333333333333333333333333333333333333333333333333333",
   "type_code": "HKCategoryTypeIdentifierSleepAnalysis", "device_code": "Apple Health", "source_code": "com.example.watch",
   "start_at": "2026-12-01T01:00:00Z", "end_at": "2026-12-01T02:00:00Z", "start_ms": 1796086800000, "end_ms": 1796090400000,
   "payload": {}, "semantic_key": "a000000000000000000000000000000000000000000000000000000000000003", "metric": "sleep.stage",
   "value_text": "HKCategoryValueSleepAnalysisAsleepCore", "unit": "interval", "unit_status": "confirmed", "flags": {}},
  {"record_key": "aaaaaaaa-0000-4000-8000-000000000004", "record_hash": "4444444444444444444444444444444444444444444444444444444444444444",
   "type_code": "HKWorkoutTypeIdentifier", "device_code": "Apple Health", "source_code": "com.example.watch",
   "start_at": "2026-12-01T07:00:00Z", "end_at": "2026-12-01T07:30:00Z", "start_ms": 1796108400000, "end_ms": 1796110200000,
   "payload": {}}
]$j$::jsonb, '[]'::jsonb, 'worker:test') AS first \gset
SELECT device_sync.import_batch(:b1, '[]', '[]', 'worker:test') AS again \gset
RESET ROLE;
SELECT pg_temp.assert((:'first'::jsonb)->>'status' = 'imported' AND ((:'first'::jsonb)->>'records')::int = 4
                      AND ((:'first'::jsonb)->>'observations')::int = 3 AND ((:'first'::jsonb)->>'superseded')::int = 1,
                      'batch 1 imported: 4 records, 3 observations, 1 replaced');
SELECT pg_temp.assert((:'again'::jsonb)->>'status' = 'already_imported', 'a batch is imported once');
SELECT pg_temp.assert((SELECT is_preferred FROM health.observations WHERE semantic_key = 'a000000000000000000000000000000000000000000000000000000000000001') = false
                      AND (SELECT flags ? 'superseded' FROM health.observations WHERE semantic_key = 'a000000000000000000000000000000000000000000000000000000000000001')
                      AND (SELECT is_preferred FROM health.observations WHERE semantic_key = 'a000000000000000000000000000000000000000000000000000000000000002'),
                      'the higher sync version stays preferred');
SELECT pg_temp.assert((SELECT ingest_source = 'apple_health_sync' AND evidence_domain = 'wellbeing' AND kind = 'PulsHealth batch'
                         FROM health.source_files WHERE id = (SELECT source_file_id FROM device_sync.batch_imports WHERE batch_pk = :b1)),
                      'one wellbeing source file per batch');

-- Batch 2: the same sample again (repeated) and a deletion of the preferred version.
SET ROLE health_stats_writer;
SELECT device_sync.import_batch(:b2, $j$[
  {"record_key": "aaaaaaaa-0000-4000-8000-000000000002", "record_hash": "2222222222222222222222222222222222222222222222222222222222222222",
   "type_code": "HKQuantityTypeIdentifierHeartRate", "device_code": "Apple Health", "source_code": "com.example.watch",
   "start_at": "2026-12-01T06:00:00Z", "end_at": "2026-12-01T06:00:00Z", "start_ms": 1796104800000, "end_ms": 1796104800000,
   "native_id": "hr-1", "record_version": 2, "payload": {},
   "semantic_key": "a000000000000000000000000000000000000000000000000000000000000002", "metric": "heart_rate.dynamic",
   "value_num": "62", "unit": "bpm", "raw_unit": "count/min", "unit_status": "confirmed", "flags": {}}
]$j$::jsonb, '["a000000000000000000000000000000000000000000000000000000000000002", "f000000000000000000000000000000000000000000000000000000000000000"]',
   'worker:test') AS second \gset
SELECT device_sync.fail_batch(:b3, 'invalid_batch', 'worker:test') AS failed \gset
RESET ROLE;
SELECT pg_temp.assert(((:'second'::jsonb)->>'repeated')::int = 1 AND ((:'second'::jsonb)->>'deleted')::int = 1
                      AND ((:'second'::jsonb)->>'deletions')::int = 2
                      AND (:'second'::jsonb)->'deleted_ranges' ? 'heart_rate.dynamic', 'batch 2: repeat kept once, one deletion');
SELECT pg_temp.assert((SELECT NOT is_preferred AND flags ? 'deleted_in_source' FROM health.observations
                        WHERE semantic_key = 'a000000000000000000000000000000000000000000000000000000000000002'),
                      'deleted sample stays, not preferred');
SELECT pg_temp.assert((SELECT count(*) FROM health.observations WHERE ingest_source = 'apple_health_sync') = 3,
                      'nothing removed');
SELECT pg_temp.assert(:'failed'::boolean AND (SELECT status = 'failed' AND error_code = 'invalid_batch'
                                               FROM device_sync.batch_imports WHERE batch_pk = :b3), 'failed batch recorded');
SELECT pg_temp.expect_error('health_stats_writer', format('SELECT device_sync.import_batch(%s, %L, %L, %L)', 999999, '[]', '[]', 'x'),
                            '22023', 'unknown batch');
SELECT pg_temp.expect_error('health_stats_writer', format('SELECT device_sync.import_batch(%s, %L, %L, %L)', :b1, '{}', '[]', 'x'),
                            '22023', 'records must be an array');
SELECT pg_temp.expect_error('health_stats_writer', format('SELECT device_sync.fail_batch(%s, %L, %L)', :b1, 'Bad Code', 'x'),
                            '22023', 'error code format');

ROLLBACK;

\echo 'ALL 015 CHECKS PASSED'
