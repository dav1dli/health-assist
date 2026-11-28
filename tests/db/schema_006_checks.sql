-- Assertion checks for src/db/schema/006_sleep_coverage.sql. Run as the bootstrap superuser
-- after roles.sql and 001-006. Every check raises on failure (psql ON_ERROR_STOP); all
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

-- ---- Columns --------------------------------------------------------------------------------
SELECT pg_temp.assert((SELECT count(*) FROM information_schema.columns
                        WHERE table_schema = 'wellbeing' AND table_name = 'sleep_days' AND is_nullable = 'YES'
                          AND (column_name, data_type) IN (('sleep_onset_at', 'timestamp with time zone'),
                                                           ('final_wake_at', 'timestamp with time zone'),
                                                           ('stage_coverage', 'numeric'),
                                                           ('main_session', 'integer'),
                                                           ('utc_offset_minutes', 'integer'))) = 5,
                      'five nullable sleep_days columns');

-- ---- Flag vocabulary ------------------------------------------------------------------------
SELECT pg_temp.assert(wellbeing.valid_flags(ARRAY['low_coverage', 'inputs_discarded', 'overlap_resolved'])
                      AND wellbeing.valid_flags(ARRAY['partial', 'tie_resolved'])
                      AND NOT wellbeing.valid_flags(ARRAY['made_up']), 'flag vocabulary');

-- ---- Rows (as the stats writer, like a refresh) ------------------------------------------------
-- A pre-006 night (no coverage) with 'partial' stays valid.
SET ROLE health_stats_writer;
INSERT INTO wellbeing.sleep_days (subject_key, day, source_key, method_version, device_code, source_code, sleep_ms,
                                  session_ms, covered_ms, awake_ms, nap_ms, unknown_ms, session_count, conflict_count,
                                  flags)
VALUES ('default', DATE '2024-01-09', repeat('a', 64), 'sleep-v5', 'watch', 'app', 1, 10, 5, 0, 0, 0, 1, 0, '{partial}');
-- A night at exactly 80 % is not low; below 80 % carries low_coverage.
INSERT INTO wellbeing.sleep_days (subject_key, day, source_key, method_version, device_code, source_code, sleep_ms,
                                  session_ms, covered_ms, awake_ms, nap_ms, unknown_ms, session_count, conflict_count,
                                  flags, sleep_onset_at, final_wake_at, stage_coverage, main_session, utc_offset_minutes)
VALUES ('default', DATE '2024-01-10', repeat('a', 64), 'sleep-v6', 'watch', 'app', 1, 10, 8, 0, 0, 0, 1, 0,
        '{}', '2024-01-09T22:30:00Z', '2024-01-10T05:30:00Z', 80.0, 0, 60),
       ('default', DATE '2024-01-11', repeat('a', 64), 'sleep-v6', 'watch', 'app', NULL, 10, 7, 0, 0, 0, 1, 0,
        '{low_coverage,inputs_discarded}', NULL, NULL, 79.9, 0, 60);
RESET ROLE;
SELECT pg_temp.assert((SELECT count(*) FROM wellbeing.sleep_days WHERE source_key = repeat('a', 64)) = 3, 'rows stored');

-- ---- Constraints ----------------------------------------------------------------------------
SELECT pg_temp.expect_error('health_stats_writer',
    $q$INSERT INTO wellbeing.sleep_days (subject_key, day, source_key, method_version, device_code, source_code,
           session_ms, covered_ms, awake_ms, nap_ms, unknown_ms, session_count, conflict_count, flags, stage_coverage,
           main_session, utc_offset_minutes)
       VALUES ('default', DATE '2024-02-01', repeat('a', 64), 'sleep-v6', 'w', 'a', 10, 7, 0, 0, 0, 1, 0, '{}', 79.9,
               0, 0)$q$, '23514', 'coverage below 80 needs low_coverage');
SELECT pg_temp.expect_error('health_stats_writer',
    $q$INSERT INTO wellbeing.sleep_days (subject_key, day, source_key, method_version, device_code, source_code,
           session_ms, covered_ms, awake_ms, nap_ms, unknown_ms, session_count, conflict_count, flags, stage_coverage)
       VALUES ('default', DATE '2024-02-02', repeat('a', 64), 'sleep-v6', 'w', 'a', 10, 8, 0, 0, 0, 1, 0,
               '{low_coverage}', 80.0)$q$, '23514', 'exactly 80 is not low');
SELECT pg_temp.expect_error('health_stats_writer',
    $q$INSERT INTO wellbeing.sleep_days (subject_key, day, source_key, method_version, device_code, source_code,
           session_ms, covered_ms, awake_ms, nap_ms, unknown_ms, session_count, conflict_count, flags, stage_coverage)
       VALUES ('default', DATE '2024-02-03', repeat('a', 64), 'sleep-v6', 'w', 'a', 10, 9, 0, 0, 0, 1, 0,
               '{partial}', 90.0)$q$, '23514', 'no partial with coverage');
SELECT pg_temp.expect_error('health_stats_writer',
    $q$INSERT INTO wellbeing.sleep_days (subject_key, day, source_key, method_version, device_code, source_code,
           session_ms, covered_ms, awake_ms, nap_ms, unknown_ms, session_count, conflict_count, stage_coverage)
       VALUES ('default', DATE '2024-02-04', repeat('a', 64), 'sleep-v6', 'w', 'a', 10, 9, 0, 0, 0, 1, 0, 100.1)$q$,
    '23514', 'coverage above 100');
SELECT pg_temp.expect_error('health_stats_writer',
    $q$INSERT INTO wellbeing.sleep_days (subject_key, day, source_key, method_version, device_code, source_code,
           session_ms, covered_ms, awake_ms, nap_ms, unknown_ms, session_count, conflict_count, sleep_onset_at,
           utc_offset_minutes)
       VALUES ('default', DATE '2024-02-05', repeat('a', 64), 'sleep-v6', 'w', 'a', 10, 9, 0, 0, 0, 1, 0,
               '2024-02-05T00:00:00Z', 0)$q$, '23514', 'onset without final wake');
SELECT pg_temp.expect_error('health_stats_writer',
    $q$INSERT INTO wellbeing.sleep_days (subject_key, day, source_key, method_version, device_code, source_code,
           session_ms, covered_ms, awake_ms, nap_ms, unknown_ms, session_count, conflict_count, sleep_onset_at,
           final_wake_at, utc_offset_minutes)
       VALUES ('default', DATE '2024-02-06', repeat('a', 64), 'sleep-v6', 'w', 'a', 10, 9, 0, 0, 0, 1, 0,
               '2024-02-06T05:00:00Z', '2024-02-06T05:00:00Z', 0)$q$, '23514', 'final wake after onset');
SELECT pg_temp.expect_error('health_stats_writer',
    $q$INSERT INTO wellbeing.sleep_days (subject_key, day, source_key, method_version, device_code, source_code,
           session_ms, covered_ms, awake_ms, nap_ms, unknown_ms, session_count, conflict_count, sleep_onset_at,
           final_wake_at)
       VALUES ('default', DATE '2024-02-07', repeat('a', 64), 'sleep-v6', 'w', 'a', 10, 9, 0, 0, 0, 1, 0,
               '2024-02-07T00:00:00Z', '2024-02-07T05:00:00Z')$q$, '23514', 'timing needs the clock offset');
SELECT pg_temp.expect_error('health_stats_writer',
    $q$INSERT INTO wellbeing.sleep_days (subject_key, day, source_key, method_version, device_code, source_code,
           session_ms, covered_ms, awake_ms, nap_ms, unknown_ms, session_count, conflict_count, utc_offset_minutes)
       VALUES ('default', DATE '2024-02-08', repeat('a', 64), 'sleep-v6', 'w', 'a', 10, 9, 0, 0, 0, 1, 0, 900)$q$,
    '23514', 'offset within 14 hours');
SELECT pg_temp.expect_error('health_stats_writer',
    $q$INSERT INTO wellbeing.sleep_days (subject_key, day, source_key, method_version, device_code, source_code,
           session_ms, covered_ms, awake_ms, nap_ms, unknown_ms, session_count, conflict_count, flags)
       VALUES ('default', DATE '2024-02-09', repeat('a', 64), 'sleep-v6', 'w', 'a', 10, 9, 0, 0, 0, 1, 0,
               '{made_up}')$q$, '23514', 'unknown flag');

-- ---- Grants unchanged: readers read the new columns, only the stats writer writes ---------------
SELECT pg_temp.assert(has_column_privilege('health_web_read', 'wellbeing.sleep_days', 'stage_coverage', 'SELECT')
                      AND has_column_privilege('health_agent', 'wellbeing.sleep_days', 'final_wake_at', 'SELECT')
                      AND NOT has_table_privilege('health_web_read', 'wellbeing.sleep_days', 'INSERT'),
                      'grants on the new columns');

ROLLBACK;

\echo 'ALL 006 CHECKS PASSED'
