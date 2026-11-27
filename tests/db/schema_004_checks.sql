-- Assertion checks for src/db/schema/004_wellbeing.sql. Run as the bootstrap superuser
-- after roles.sql and 001-004. Every check raises on failure (psql ON_ERROR_STOP); all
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

-- ---- Lock registry ----------------------------------------------------------------------
SELECT pg_temp.assert(ops.lock_id('spo2_refresh') = 72419336 AND ops.lock_id('body_measurements') = 72419337,
                      'new lock ids');
SELECT pg_temp.assert((SELECT count(*) = count(DISTINCT lock_id) FROM ops.lock_ids), 'lock ids unique');

-- ---- ingest_source widened, named constraints ---------------------------------------------
SELECT pg_temp.assert((SELECT count(*) FROM pg_constraint
                        WHERE conname LIKE '%_ingest_source_known'
                          AND pg_get_constraintdef(oid) LIKE '%manual_entry%') = 5, 'five widened constraints');
SELECT pg_temp.assert(NOT EXISTS (SELECT 1 FROM pg_constraint c
                                   WHERE c.contype = 'c' AND pg_get_constraintdef(c.oid) LIKE '%huawei_health_export%'
                                     AND pg_get_constraintdef(c.oid) NOT LIKE '%manual_entry%'
                                     AND c.conrelid IN ('health.source_files'::regclass, 'health.observations'::regclass,
                                                        'health.quality_issues'::regclass,
                                                        'wellbeing.weight_days'::regclass,
                                                        'wellbeing.bp_measurements'::regclass)),
                      'no narrow ingest_source check left');
SELECT pg_temp.assert(wellbeing.valid_flags(ARRAY['tie_resolved', 'offset_assumed'])
                      AND NOT wellbeing.valid_flags(ARRAY['made_up']), 'flag vocabulary');

-- ---- Job requests accept spo2 --------------------------------------------------------------
DO $$
DECLARE v_row ops.jobs;
BEGIN
    SET LOCAL ROLE health_web_write;
    SELECT * INTO v_row FROM ops.request_job('00000000-0000-4000-8000-000000000004', 'refresh_wellbeing', 'default',
                                             '{"metric": "spo2"}', 'google:admin@example.test', 'synthetic check');
    RESET ROLE;
    IF v_row.params ->> 'metric' IS DISTINCT FROM 'spo2' THEN
        RAISE EXCEPTION 'CHECK FAILED [spo2 refresh request]';
    END IF;
    BEGIN
        PERFORM ops.request_job('00000000-0000-4000-8000-000000000005', 'refresh_wellbeing', 'default',
                                '{"metric": "steps"}', 'google:admin@example.test', 'synthetic check');
        RAISE EXCEPTION 'CHECK FAILED [unknown metric accepted]';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;
END $$;

-- ---- New tables and grants ----------------------------------------------------------------
SELECT pg_temp.assert(to_regclass('wellbeing.spo2_days') IS NOT NULL AND to_regclass('wellbeing.spo2_samples') IS NOT NULL
                      AND to_regclass('wellbeing.resting_heart_rate_days') IS NOT NULL, 'new tables');
SELECT pg_temp.assert(bool_and(has_table_privilege('health_web_read', t, 'SELECT')
                               AND has_table_privilege('health_agent', t, 'SELECT')
                               AND has_table_privilege('health_stats_writer', t, 'INSERT')
                               AND has_table_privilege('health_stats_writer', t, 'DELETE')
                               AND NOT has_table_privilege('health_web_write', t, 'INSERT')
                               AND NOT has_table_privilege('health_web_read', t, 'INSERT')), 'new table grants')
  FROM unnest(ARRAY['wellbeing.spo2_days', 'wellbeing.spo2_samples', 'wellbeing.resting_heart_rate_days']) t;
SELECT pg_temp.assert(NOT has_table_privilege('health_web_write', 'health.observations', 'INSERT'),
                      'web writer has no direct DML');

-- ---- Indexes ------------------------------------------------------------------------------
SELECT pg_temp.assert(to_regclass('wellbeing.sleep_days_series') IS NULL AND to_regclass('wellbeing.bp_series') IS NULL
                      AND to_regclass('wellbeing.weight_days_series') IS NULL
                      AND to_regclass('wellbeing.heart_rate_days_series') IS NULL, 'method-led indexes dropped');
SELECT pg_temp.assert(bool_and(to_regclass(i) IS NOT NULL), 'read indexes present')
  FROM unnest(ARRAY['wellbeing.sleep_days_source', 'wellbeing.weight_days_source', 'wellbeing.heart_rate_days_source',
                    'wellbeing.bp_source_day', 'wellbeing.bp_source_time', 'wellbeing.bp_latest',
                    'wellbeing.spo2_days_source', 'wellbeing.resting_heart_rate_days_source',
                    'wellbeing.activity_hours_source_day', 'wellbeing.activity_hours_day',
                    'wellbeing.activity_workouts_day']) i;

-- ---- Manual body measurement ----------------------------------------------------------------
SELECT pg_temp.assert(has_function_privilege('health_web_write',
                          'wellbeing.add_body_measurement(text, text, date, numeric, text)', 'EXECUTE')
                      AND NOT has_function_privilege('health_web_read',
                          'wellbeing.add_body_measurement(text, text, date, numeric, text)', 'EXECUTE'),
                      'manual entry grants');
DO $$
DECLARE
    v_status TEXT;
    v_obs    BIGINT;
    v_row    RECORD;
BEGIN
    SET LOCAL ROLE health_web_write;
    SELECT status, observation_id INTO v_status, v_obs
      FROM wellbeing.add_body_measurement('default', 'body_composition.fat_percentage', DATE '2024-03-01', 21.5,
                                          'google:user@example.test');
    IF v_status <> 'saved' OR v_obs IS NULL THEN
        RAISE EXCEPTION 'CHECK FAILED [manual entry saved]: %', v_status;
    END IF;
    FOR v_status IN
        SELECT status FROM wellbeing.add_body_measurement('default', 'body_composition.fat_percentage', DATE '2024-03-01', 0, 'x')
        UNION ALL SELECT status FROM wellbeing.add_body_measurement('default', 'body_composition.fat_percentage', DATE '2024-03-01', 100.5, 'x')
        UNION ALL SELECT status FROM wellbeing.add_body_measurement('default', 'body_weight', DATE '2024-03-01', 70.123, 'x')
        UNION ALL SELECT status FROM wellbeing.add_body_measurement('default', 'lab.glucose', DATE '2024-03-01', 5, 'x')
        UNION ALL SELECT status FROM wellbeing.add_body_measurement('default', 'body_weight', CURRENT_DATE + 30, 70, 'x')
        UNION ALL SELECT status FROM wellbeing.add_body_measurement('nobody', 'body_weight', DATE '2024-03-01', 70, 'x')
        UNION ALL SELECT status FROM wellbeing.add_body_measurement('default', 'body_weight', DATE '2024-03-01', 70, '')
    LOOP
        IF v_status <> 'invalid' THEN
            RAISE EXCEPTION 'CHECK FAILED [invalid manual entry accepted]';
        END IF;
    END LOOP;
    RESET ROLE;

    SELECT o.origin, o.evidence_domain, o.ingest_source, o.unit, o.unit_status, o.time_precision, o.value_num,
           sr.type_code, sr.payload ->> 'entered_by' AS actor, sf.kind, sf.evidence_domain AS file_domain,
           sf.sha256 = sr.record_hash AS hashes_match
      INTO v_row
      FROM health.observations o
      JOIN health.observation_sources os ON os.observation_id = o.id
      JOIN health.source_records sr ON sr.id = os.record_id
      JOIN health.source_files sf ON sf.id = sr.source_file_id
     WHERE o.id = v_obs;
    IF v_row.origin <> 'manual' OR v_row.evidence_domain <> 'wellbeing' OR v_row.ingest_source <> 'manual_entry'
       OR v_row.unit <> '%' OR v_row.unit_status <> 'confirmed' OR v_row.time_precision <> 'day'
       OR v_row.value_num <> 21.5 OR v_row.type_code <> 'manual entry' OR v_row.actor <> 'google:user@example.test'
       OR v_row.kind <> 'manual entry' OR v_row.file_domain <> 'wellbeing' OR NOT v_row.hashes_match THEN
        RAISE EXCEPTION 'CHECK FAILED [manual entry provenance]: %', row_to_json(v_row);
    END IF;
    IF EXISTS (SELECT 1 FROM health.exact_observations WHERE id = v_obs) THEN
        RAISE EXCEPTION 'CHECK FAILED [manual wellbeing entry visible as clinical]';
    END IF;
END $$;

ROLLBACK;

\echo 'ALL 004 CHECKS PASSED'
