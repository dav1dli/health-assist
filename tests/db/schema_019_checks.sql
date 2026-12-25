-- Assertion checks for src/db/schema/019_synced_workouts.sql. Run as the bootstrap superuser
-- after roles.sql and 001-019. Every check raises on failure (psql ON_ERROR_STOP); all data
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

SELECT pg_temp.assert(device_sync.rebuild_target('activity.workout') = 'activity', 'workouts rebuild activity');
SELECT pg_temp.assert(
    has_table_privilege('health_web_read', 'wellbeing.workout_days', 'SELECT')
    AND has_table_privilege('health_stats_writer', 'wellbeing.activity_workouts', 'INSERT')
    AND has_table_privilege('health_stats_writer', 'wellbeing.activity_workouts', 'DELETE')
    AND NOT has_table_privilege('health_web_read', 'wellbeing.activity_workouts', 'INSERT'), 'grants');

INSERT INTO health.source_files (subject_key, path, sha256, bytes, kind, evidence_domain, ingest_source)
VALUES ('default', 'synthetic/workouts', repeat('a', 64), 1, 'test', 'wellbeing', 'apple_health_sync') RETURNING id AS file \gset
INSERT INTO health.source_records (subject_key, source_file_id, record_key, record_hash, type_code, time_precision, payload)
VALUES ('default', :file, 'w', repeat('a', 64), 'test', 'unknown', '{}') RETURNING id AS record \gset
INSERT INTO wellbeing.activity_sources VALUES ('default', repeat('a', 64), 'Apple Health', 'app', 'apple-health-sync-v1', 'source');

CREATE FUNCTION pg_temp.workout(p_key TEXT, p_activity TEXT, p_minutes INT, p_record BIGINT) RETURNS TEXT LANGUAGE sql AS $$
    SELECT format('INSERT INTO wellbeing.activity_workouts (subject_key, source_key, workout_key, day, start_at, end_at,
                       utc_offset_minutes, activity, duration_ms, raw_values, record_id)
                   VALUES (''default'', %L, %L, ''2026-12-01'', ''2026-12-01 09:00+00'', ''2026-12-01 10:00+00'', 0, %L, %s,
                           ''{}'', %s)', repeat('a', 64), repeat(p_key, 64), p_activity, p_minutes * 60000, p_record)
$$;
SELECT pg_temp.expect_error('health_stats_writer', pg_temp.workout('1', 'strength_training', 30, :record), NULL, 'any snake_case type');
SELECT pg_temp.expect_error('health_stats_writer', pg_temp.workout('2', 'walking', 15, :record), NULL, 'a type of the export');
SELECT pg_temp.expect_error('health_stats_writer', pg_temp.workout('3', 'walking', 1, :record), NULL, 'a very short workout');
SELECT pg_temp.expect_error('health_stats_writer', pg_temp.workout('4', 'Not A Name', 30, :record), '23514', 'type format');
SELECT pg_temp.assert((SELECT workouts = 2 AND duration_ms = 2700000 FROM wellbeing.workout_days), 'totals without the short one');

ROLLBACK;

\echo 'ALL 019 CHECKS PASSED'
