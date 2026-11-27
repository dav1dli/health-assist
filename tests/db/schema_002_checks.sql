-- Assertion checks for src/db/schema/002_admin_jobs.sql. Run as the bootstrap superuser
-- after roles.sql, 001 and 002. Every check raises on failure (psql ON_ERROR_STOP); all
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

-- Exactly one error_code check, with the widened vocabulary.
SELECT pg_temp.assert((SELECT count(*) FROM pg_constraint WHERE conrelid = 'ops.jobs'::regclass AND contype = 'c'
                        AND pg_get_constraintdef(oid) LIKE '%worker_interrupted%') = 1, 'one error_code check');

-- Grants.
SELECT pg_temp.assert(has_function_privilege('health_stats_writer', 'ops.record_job_result(uuid, jsonb, text)', 'EXECUTE')
                      AND NOT has_function_privilege('health_web_write', 'ops.record_job_result(uuid, jsonb, text)', 'EXECUTE')
                      AND NOT has_function_privilege('health_web_read', 'ops.record_job_result(uuid, jsonb, text)', 'EXECUTE')
                      AND NOT has_function_privilege('health_agent', 'ops.record_job_result(uuid, jsonb, text)', 'EXECUTE'),
                      'record_job_result only for the worker');
SELECT pg_temp.assert(has_table_privilege('health_web_read', 'ops.job_results', 'SELECT')
                      AND NOT has_table_privilege('health_agent', 'ops.job_results', 'SELECT')
                      AND NOT has_table_privilege('health_web_write', 'ops.job_results', 'INSERT'),
                      'job_results readable by the web, not writable');
SELECT pg_temp.assert(has_column_privilege('health_stats_writer', 'intake.documents', 'sha256', 'SELECT')
                      AND NOT has_column_privilege('health_stats_writer', 'intake.documents', 'original', 'SELECT')
                      AND NOT has_column_privilege('health_stats_writer', 'intake.documents', 'filename', 'SELECT'),
                      'worker reads upload hashes only');

-- Worker lifecycle with the new codes.
SET ROLE health_web_write;
SELECT ops.request_job('00000000-0000-4000-8000-000000000001', 'refresh_wellbeing', 'default',
                       '{"metric": "all"}', 'local:admin', 'synthetic refresh');
RESET ROLE;
SET ROLE health_stats_writer;
SELECT ops.start_next_job('worker:test');
SELECT ops.record_job_result('00000000-0000-4000-8000-000000000001', '{"message": "synthetic"}', 'worker:test');
SELECT ops.finish_job('00000000-0000-4000-8000-000000000001', 'failed', 'not_implemented', 'worker:test');
RESET ROLE;
SELECT pg_temp.assert((SELECT state || '/' || error_code FROM ops.jobs) = 'failed/not_implemented', 'not_implemented recorded');
SELECT pg_temp.assert((SELECT result ->> 'message' FROM ops.job_results) = 'synthetic', 'result recorded');
SELECT pg_temp.expect_error('health_stats_writer',
    $q$SELECT ops.record_job_result('00000000-0000-4000-8000-000000000001', '{}', 'worker:test')$q$,
    '22023', 'result only while running');
SELECT pg_temp.expect_error('health_stats_writer',
    $q$SELECT ops.finish_job('00000000-0000-4000-8000-000000000001', 'failed', 'made_up', 'worker:test')$q$,
    '22023', 'unknown error code refused');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT ops.record_job_result('00000000-0000-4000-8000-000000000001', '{}', 'local:admin')$q$,
    '42501', 'web cannot record results');

ROLLBACK;

\echo 'ALL 002 CHECKS PASSED'
