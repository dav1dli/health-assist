-- Assertion checks for src/db/schema/018_sync_identity_per_type.sql. Run as the bootstrap
-- superuser after roles.sql and 001-018. Every check raises on failure (psql ON_ERROR_STOP); all
-- data written here is synthetic and rolled back at the end.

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

INSERT INTO device_sync.connections (subject_key, label, user_id, token_sha256, token_hint, created_by)
VALUES ('default', 'Phone', '0b0e0a0d-0000-4000-8000-00000000c0de', repeat('a', 64), 'abcd', 'test');
INSERT INTO device_sync.batches (connection_id, subject_key, batch_id, reason, line_counts, type_counts, body_gzip,
                                 body_sha256, body_bytes)
SELECT id, 'default', '11111111-0000-4000-8000-000000000001', 'backfill', '{}', '{}', '\x1f8b'::bytea, repeat('b', 64), 100
  FROM device_sync.connections;

-- One weigh-in as three samples with one sync identifier, the weight also in an older version.
SELECT jsonb_agg(jsonb_build_object(
           'record_key', 'k' || n, 'record_hash', repeat(n::text, 64), 'type_code', type, 'device_code', 'Apple Health',
           'source_code', 'com.example.scale', 'start_at', '2026-12-01T07:00:00Z', 'end_at', '2026-12-01T07:00:00Z',
           'native_id', 'weigh-in-1', 'record_version', version, 'payload', '{}'::jsonb, 'semantic_key', repeat(n::text, 64),
           'metric', metric, 'value_num', value, 'unit', unit, 'unit_status', 'confirmed', 'flags', '{}'::jsonb)) AS records
  FROM (VALUES (1, 'BodyMass', 'body_weight', 71, 'kg', 1), (2, 'BodyMass', 'body_weight', 70, 'kg', 2),
               (3, 'BodyFat', 'body_composition.fat_percentage', 20, '%', 2)) v(n, type, metric, value, unit, version) \gset
SET ROLE health_stats_writer;
SELECT device_sync.import_batch((SELECT min(id) FROM device_sync.batches), :'records'::jsonb, '[]', 'worker:test') AS answer \gset
RESET ROLE;
SELECT pg_temp.assert((:'answer'::jsonb ->> 'superseded')::int = 1
                      AND (SELECT array_agg(value_num::int ORDER BY value_num) FROM health.observations
                            WHERE ingest_source = 'apple_health_sync' AND is_preferred) = ARRAY[20, 70],
                      'only the older version of the same type is replaced');

ROLLBACK;

\echo 'ALL 018 CHECKS PASSED'
