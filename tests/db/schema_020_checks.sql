-- Assertion checks for src/db/schema/020_sample_reads.sql. Run as the bootstrap superuser
-- after roles.sql and 001-020. Every check raises on failure (psql ON_ERROR_STOP); all data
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

-- ---- Dropped copies, kept summaries --------------------------------------------------------
SELECT pg_temp.assert(to_regclass('wellbeing.heart_rate_samples') IS NULL
                      AND to_regclass('wellbeing.spo2_samples') IS NULL
                      AND to_regprocedure('wellbeing.validate_heart_rate_sample()') IS NULL
                      AND to_regprocedure('wellbeing.validate_spo2_sample()') IS NULL, 'day chart copies dropped');
SELECT pg_temp.assert(to_regclass('wellbeing.heart_rate_days') IS NOT NULL
                      AND to_regclass('wellbeing.spo2_days') IS NOT NULL, 'daily summaries kept');

-- ---- Privileges ----------------------------------------------------------------------------
SELECT pg_temp.assert(bool_and(has_function_privilege(r, f, 'EXECUTE')), 'readers may call samples()')
  FROM unnest(ARRAY['health_agent', 'health_web_read', 'health_stats_writer']) r,
       (SELECT 'wellbeing.samples(text,text[],timestamptz,timestamptz)'::text AS f) f;
SELECT pg_temp.assert(NOT bool_or(has_function_privilege(r, f, 'EXECUTE')), 'nobody else may')
  FROM unnest(ARRAY['health_web_write', 'health_intake_agent', 'health_device_ingest']) r,
       (SELECT 'wellbeing.samples(text,text[],timestamptz,timestamptz)'::text AS f) f;
-- Security invoker without settings: the planner can inline it, and it adds no rights.
SELECT pg_temp.assert(NOT prosecdef AND proconfig IS NULL AND provolatile = 's', 'inlinable, invoker rights')
  FROM pg_proc WHERE oid = 'wellbeing.samples(text,text[],timestamptz,timestamptz)'::regprocedure;

-- ---- Rows ------------------------------------------------------------------------------------
SELECT health.create_subject('other20', 'Synthetic Other', 'UTC', 'check');
INSERT INTO health.observations (subject_key, semantic_key, metric, value_num, unit, unit_status, origin, quality_status,
                                 start_at, collection_date, time_precision, is_preferred, evidence_domain, ingest_source)
VALUES ('default', repeat('1', 64), 'heart_rate.dynamic', 1, 'bpm', 'confirmed', 'device', 'valid',
        '2030-01-01 23:59:59.999+00', NULL, 'second', true, 'wellbeing', 'apple_health_sync'),
       ('default', repeat('2', 64), 'heart_rate.dynamic', 2, 'bpm', 'confirmed', 'device', 'valid',
        '2030-01-02 00:00+00', NULL, 'second', true, 'wellbeing', 'apple_health_sync'),
       ('default', repeat('3', 64), 'heart_rate.dynamic', 3, 'bpm', 'confirmed', 'device', 'valid',
        '2030-01-02 12:00+00', NULL, 'second', false, 'wellbeing', 'apple_health_sync'),
       ('default', repeat('4', 64), 'heart_rate.dynamic', 4, 'bpm', 'confirmed', 'device', 'valid',
        NULL, '2030-01-02', 'day', true, 'wellbeing', 'huawei_health_export'),
       ('default', repeat('5', 64), 'heart_rate.dynamic', 5, 'bpm', 'confirmed', 'device', 'valid',
        '2030-01-03 00:00+00', NULL, 'second', true, 'wellbeing', 'apple_health_sync'),
       ('default', repeat('6', 64), 'heart_rate.dynamic', 6, 'bpm', 'confirmed', 'device', 'valid',
        NULL, '2030-01-03', 'day', true, 'wellbeing', 'huawei_health_export'),
       ('default', repeat('7', 64), 'oxygen_saturation', 7, '%', 'confirmed', 'device', 'valid',
        '2030-01-02 12:00+00', NULL, 'second', true, 'wellbeing', 'apple_health_sync'),
       ('default', repeat('8', 64), 'heart_rate.dynamic', 8, 'bpm', 'confirmed', 'clinical', 'valid',
        '2030-01-02 12:00+00', NULL, 'second', true, 'clinical', 'reviewed_medical'),
       ('other20', repeat('9', 64), 'heart_rate.dynamic', 9, 'bpm', 'confirmed', 'device', 'valid',
        '2030-01-02 12:00+00', NULL, 'second', true, 'wellbeing', 'apple_health_sync');

SELECT pg_temp.assert((SELECT array_agg(value_num::int ORDER BY value_num)
                         FROM wellbeing.samples('default', ARRAY['heart_rate.dynamic'], '2030-01-02 00:00+00',
                                                '2030-01-03 00:00+00')) = ARRAY[2, 3, 4],
                      'half-open range, not preferred rows included, never clinical or another subject');
SELECT pg_temp.assert((SELECT array_agg(value_num::int ORDER BY value_num)
                         FROM wellbeing.samples('default', NULL, '-infinity', 'infinity')
                        WHERE coalesce(start_at, collection_date::timestamptz) >= '2030-01-01') = ARRAY[1, 2, 3, 4, 5, 6, 7],
                      'open range, every metric');

ROLLBACK;
