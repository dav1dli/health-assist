-- Assertion checks for src/db/schema/017_bp_time_pairing.sql. Run as the bootstrap superuser
-- after roles.sql and 001-017. Every check raises on failure (psql ON_ERROR_STOP); all data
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

SELECT pg_temp.assert(wellbeing.valid_flags(ARRAY['paired_by_time', 'sessions_from_stages'])
                      AND NOT wellbeing.valid_flags(ARRAY['x']), 'flag paired_by_time');

-- Two synced samples of one reading (ids 1, 2), another time (3), another ingest source (4, 5).
CREATE TEMP TABLE sample (n INT, id BIGINT);
GRANT SELECT ON sample TO health_stats_writer;
WITH added AS (
    INSERT INTO health.observations (subject_key, semantic_key, metric, value_num, unit, unit_status, origin,
                                     quality_status, start_at, end_at, time_precision, device_code, source_code,
                                     evidence_domain, ingest_source)
    SELECT 'default', repeat(v.n::text, 64), 'blood_pressure.' || v.part, v.value, 'mmHg', 'confirmed', 'device',
           'valid', v.at, v.at, 'millisecond', 'Apple Health', 'com.example.cuff', 'wellbeing', v.ingest
      FROM (VALUES (1, 'systolic', 128, '2026-12-01 07:00+00'::timestamptz, 'apple_health_sync'),
                   (2, 'diastolic', 82, '2026-12-01 07:00+00', 'apple_health_sync'),
                   (3, 'diastolic', 81, '2026-12-01 07:01+00', 'apple_health_sync'),
                   (4, 'systolic', 128, '2026-12-01 07:00+00', 'huawei_health_export'),
                   (5, 'diastolic', 82, '2026-12-01 07:00+00', 'huawei_health_export')) v(n, part, value, at, ingest)
    RETURNING id, semantic_key)
INSERT INTO sample SELECT left(semantic_key, 1)::int, id FROM added;

CREATE FUNCTION pg_temp.reading(p_systolic INT, p_diastolic INT, p_value INT, p_flags TEXT) RETURNS TEXT
    LANGUAGE sql AS $$
    SELECT format('INSERT INTO wellbeing.bp_measurements (subject_key, day, source_key, method_version, pair_key,
                       measured_at, utc_offset_minutes, device_code, source_code, ingest_source, source_type, systolic,
                       diastolic, systolic_id, diastolic_id, systolic_basis, diastolic_basis, systolic_origin,
                       diastolic_origin, flags)
                   VALUES (''default'', ''2026-12-01'', %L, ''bp-v3'', %L, ''2026-12-01 07:00+00'', 0, ''Apple Health'',
                           ''com.example.cuff'', ''apple_health_sync'', ''x'', 128, %s, %s, %s, ''source'', ''source'',
                           ''device'', ''device'', %L)', repeat('a', 64), repeat('b', 64), p_value,
                  (SELECT id FROM sample WHERE n = p_systolic), (SELECT id FROM sample WHERE n = p_diastolic), p_flags)
$$;
SELECT pg_temp.expect_error('health_stats_writer', pg_temp.reading(1, 2, 82, '{}'), '23514', 'needs the flag');
SELECT pg_temp.expect_error('health_stats_writer', pg_temp.reading(1, 3, 81, '{paired_by_time}'), '23514', 'needs the same time');
SELECT pg_temp.expect_error('health_stats_writer', pg_temp.reading(1, 2, 80, '{paired_by_time}'), '23514', 'needs the stored value');
SELECT pg_temp.expect_error('health_stats_writer', pg_temp.reading(4, 5, 82, '{paired_by_time}'), '23514', 'only synced samples');
SELECT pg_temp.expect_error('health_stats_writer', pg_temp.reading(1, 2, 82, '{paired_by_time}'), NULL, 'a pair by time is stored');
SELECT pg_temp.assert((SELECT count(*) FROM wellbeing.bp_measurements WHERE pair_key = repeat('b', 64)) = 1, 'one reading');

ROLLBACK;

\echo 'ALL 017 CHECKS PASSED'
