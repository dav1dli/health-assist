-- =====================================================================================
-- 002_admin_jobs.sql — job worker outcomes for the admin slice
-- =====================================================================================
-- Runs as health_migrator inside one transaction started by the migration runner.
--
-- 1. More job error codes: 'not_implemented' (a kind without a handler yet) and
--    'validation_failed' (a check ran and found problems).
-- 2. ops.job_results: one structured result per finished job (counts and check
--    outcomes only, never row contents), written by the worker through
--    ops.record_job_result().
-- 3. Grants: the worker may read the hash of intake uploads (deletion receipt checks);
--    the web reads job results and the lock registry (to see whether a worker runs).
--
-- No column of a bundle-carried table changes, so bundles keep the 001_baseline layout.

-- ---- 1. Error codes -----------------------------------------------------------------
-- The 001 constraint was unnamed; find it by its definition (exactly one must match).
DO $$
DECLARE v_names TEXT[];
BEGIN
    SELECT array_agg(conname) INTO v_names FROM pg_constraint
     WHERE conrelid = 'ops.jobs'::regclass AND contype = 'c'
       AND pg_get_constraintdef(oid) LIKE '%operation_failed%worker_interrupted%';
    IF coalesce(array_length(v_names, 1), 0) <> 1 THEN
        RAISE EXCEPTION 'expected one error_code check on ops.jobs, found %', v_names;
    END IF;
    EXECUTE format('ALTER TABLE ops.jobs DROP CONSTRAINT %I', v_names[1]);
END
$$;
ALTER TABLE ops.jobs ADD CONSTRAINT jobs_error_code_known
    CHECK (error_code IN ('operation_failed', 'worker_interrupted', 'not_implemented', 'validation_failed'));

-- Same signature as 001 (grants are kept); only the accepted error codes widen.
CREATE OR REPLACE FUNCTION ops.finish_job(p_job_id UUID, p_state TEXT, p_error_code TEXT, p_actor TEXT) RETURNS ops.jobs
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, ops
AS $$
DECLARE v_row ops.jobs;
BEGIN
    IF p_job_id IS NULL OR p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320
       OR p_state IS NULL OR p_state NOT IN ('succeeded', 'failed')
       OR (p_state = 'succeeded' AND p_error_code IS NOT NULL)
       OR (p_state = 'failed' AND (p_error_code IS NULL OR p_error_code NOT IN
               ('operation_failed', 'worker_interrupted', 'not_implemented', 'validation_failed'))) THEN
        RAISE EXCEPTION 'invalid job completion' USING ERRCODE = '22023';
    END IF;
    UPDATE ops.jobs SET state = p_state, finished_at = now(), error_code = p_error_code
     WHERE id = p_job_id AND state = 'running'
    RETURNING * INTO v_row;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'only running jobs can be finished' USING ERRCODE = '22023';
    END IF;
    INSERT INTO ops.job_events (job_id, event, actor, reason)
    VALUES (p_job_id, p_state, p_actor, COALESCE(p_error_code, 'job completed'));
    RETURN v_row;
END
$$;

-- ---- 2. Job results -----------------------------------------------------------------
CREATE TABLE ops.job_results (
    job_id      UUID PRIMARY KEY REFERENCES ops.jobs,
    result      JSONB NOT NULL
                CHECK (jsonb_typeof(result) = 'object' AND octet_length(result::text) <= 65536),
    recorded_by TEXT NOT NULL CHECK (length(recorded_by) BETWEEN 1 AND 320),
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
COMMENT ON TABLE ops.job_results IS 'Structured outcome of a job (counts and check results only; no row contents)';

-- Record the result of a running job (call before ops.finish_job, in the same
-- transaction). One result per job; a second call for the same job is refused.
CREATE FUNCTION ops.record_job_result(p_job_id UUID, p_result JSONB, p_actor TEXT) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, ops
AS $$
BEGIN
    IF p_job_id IS NULL OR p_result IS NULL OR jsonb_typeof(p_result) <> 'object'
       OR octet_length(p_result::text) > 65536
       OR p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320 THEN
        RAISE EXCEPTION 'invalid job result' USING ERRCODE = '22023';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM ops.jobs WHERE id = p_job_id AND state = 'running') THEN
        RAISE EXCEPTION 'only running jobs can record a result' USING ERRCODE = '22023';
    END IF;
    INSERT INTO ops.job_results (job_id, result, recorded_by) VALUES (p_job_id, p_result, p_actor);
END
$$;

-- ---- 3. Grants ----------------------------------------------------------------------
REVOKE ALL ON FUNCTION ops.record_job_result(UUID, JSONB, TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ops.record_job_result(UUID, JSONB, TEXT) TO health_stats_writer;

GRANT SELECT ON ops.job_results TO health_web_read, health_web_write;
GRANT SELECT ON ops.lock_ids TO health_web_read;

-- Deletion receipt checks compare the receipt hash with the upload hash (no bytes).
GRANT USAGE ON SCHEMA intake TO health_stats_writer;
GRANT SELECT (id, subject_key, sha256) ON intake.documents TO health_stats_writer;
