-- =====================================================================================
-- 016_device_sync_rebuild.sql — reliable rebuilds after a device sync import
-- =====================================================================================
-- Runs as health_migrator inside one transaction started by the migration runner.
-- Design: docs/spec/apple-health-sync.md §8; rules: docs/reference/wellbeing.md §2.4.
--
-- 1. device_sync.rebuild_days: the days whose derived rows are out of date. import_batch()
--    marks them in the transaction that stores the observations, the importer removes a mark
--    after rebuilding the day, so an interrupted rebuild is continued, never lost.
-- 2. import_batch() marks the days of new, replaced and deleted observations (it no longer
--    returns 'deleted_ranges'). Same signature and grants.
-- 3. device_sync.retry_failed(): failed batches count as not imported again.
-- 4. ops.request_job accepts metric 'activity' for refresh_wellbeing (same signature).
-- 5. Existing data: every day with synced observations is marked once (repairs rebuilds lost
--    before this migration), and the evidence links of the Apple Health activity series are
--    removed: nothing reads them, and the observations name the source records.
--
-- Bundles: device_sync.rebuild_days is a new carried table (TABLE_ADDING_MIGRATIONS), so a
-- rebuild still open at backup time happens after a restore; no column of an existing carried
-- table changes.

-- ---- 1. Days to rebuild ------------------------------------------------------------------------
CREATE TABLE device_sync.rebuild_days (
    subject_key TEXT NOT NULL REFERENCES health.subjects,
    target      TEXT NOT NULL CHECK (target IN ('sleep', 'weight', 'blood_pressure', 'heart_rate', 'spo2', 'activity')),
    day         DATE NOT NULL,
    marked_at   TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (subject_key, target, day)
);
COMMENT ON TABLE device_sync.rebuild_days IS 'Days whose derived wellbeing rows a device sync import made out of date';

-- What an observation metric is derived into (a refresh metric or 'activity'); NULL: nothing.
CREATE FUNCTION device_sync.rebuild_target(p_metric TEXT) RETURNS TEXT
    LANGUAGE sql IMMUTABLE
    SET search_path = pg_catalog
AS $$
    SELECT CASE
        WHEN p_metric IN ('sleep.session', 'sleep.stage') THEN 'sleep'
        WHEN p_metric = 'body_weight' THEN 'weight'
        WHEN p_metric IN ('heart_rate.dynamic', 'heart_rate.resting') THEN 'heart_rate'
        WHEN p_metric = 'oxygen_saturation' THEN 'spo2'
        WHEN p_metric IN ('blood_pressure.systolic', 'blood_pressure.diastolic') THEN 'blood_pressure'
        WHEN p_metric IN ('activity.steps', 'activity.move', 'activity.exercise') THEN 'activity'
    END
$$;

-- Marks the UTC days of the observations and one day on each side (local days differ by at
-- most one), within the days the refresh accepts (wellbeing/common.py MIN_DAY, MAX_DAY).
CREATE FUNCTION device_sync.mark_rebuild_days(p_observations BIGINT[]) RETURNS VOID
    LANGUAGE sql
    SET search_path = pg_catalog, device_sync
AS $$
    INSERT INTO device_sync.rebuild_days (subject_key, target, day)
    SELECT DISTINCT o.subject_key, device_sync.rebuild_target(o.metric), d.day::date
      FROM health.observations o
     CROSS JOIN LATERAL generate_series(
               greatest((o.start_at AT TIME ZONE 'UTC')::date - 1, DATE '1900-01-04')::timestamp,
               least((coalesce(o.end_at, o.start_at) AT TIME ZONE 'UTC')::date + 1, DATE '2099-12-29')::timestamp,
               interval '1 day') AS d(day)
     WHERE o.id = ANY(p_observations) AND o.start_at IS NOT NULL
       AND device_sync.rebuild_target(o.metric) IS NOT NULL
    ON CONFLICT (subject_key, target, day) DO UPDATE SET marked_at = clock_timestamp()
$$;

-- ---- 2. Import ------------------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION device_sync.import_batch(p_batch BIGINT, p_records JSONB, p_deletions JSONB, p_actor TEXT)
    RETURNS JSONB
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, device_sync
AS $$
DECLARE
    v_batch       RECORD;
    v_file        BIGINT;
    v_records     BIGINT;
    v_observed    BIGINT;
    v_repeated    BIGINT;
    v_superseded  BIGINT;
    v_deleted     BIGINT;
    v_replaced    BIGINT[];
    v_removed     BIGINT[];
    v_counts      JSONB;
BEGIN
    IF p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320
       OR jsonb_typeof(p_records) IS DISTINCT FROM 'array' OR jsonb_typeof(p_deletions) IS DISTINCT FROM 'array'
       OR jsonb_array_length(p_records) > 250000 OR jsonb_array_length(p_deletions) > 250000 THEN
        RAISE EXCEPTION 'invalid import request' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('device_sync_import'));
    SELECT b.id, b.connection_id, b.subject_key, b.batch_id, b.body_sha256, b.body_bytes INTO v_batch
      FROM device_sync.batches b WHERE b.id = p_batch;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'unknown batch' USING ERRCODE = '22023';
    END IF;
    IF EXISTS (SELECT 1 FROM device_sync.batch_imports i WHERE i.batch_pk = p_batch) THEN
        RETURN jsonb_build_object('status', 'already_imported');
    END IF;

    INSERT INTO health.source_files (subject_key, path, sha256, bytes, kind, evidence_domain, ingest_source,
                                     source_status, record_count)
    VALUES (v_batch.subject_key, format('device-sync/%s/%s', v_batch.connection_id, v_batch.batch_id),
            v_batch.body_sha256, v_batch.body_bytes, 'PulsHealth batch', 'wellbeing', 'apple_health_sync',
            'device_sync', jsonb_array_length(p_records))
    RETURNING id INTO v_file;

    WITH input AS (
        SELECT * FROM jsonb_to_recordset(p_records) AS r(
            record_key TEXT, record_hash TEXT, type_code TEXT, device_code TEXT, source_code TEXT,
            source_version TEXT, start_at TIMESTAMPTZ, end_at TIMESTAMPTZ, start_ms BIGINT, end_ms BIGINT,
            native_id TEXT, record_version BIGINT, payload JSONB, semantic_key TEXT, metric TEXT, value_num NUMERIC,
            value_text TEXT, unit TEXT, raw_unit TEXT, unit_status TEXT, flags JSONB)),
    records AS (
        INSERT INTO health.source_records (subject_key, source_file_id, record_key, record_hash, type_code,
                                           device_code, source_code, source_version, start_at, end_at,
                                           time_precision, payload, native_id, record_version, start_epoch_ms,
                                           end_epoch_ms)
        SELECT v_batch.subject_key, v_file, i.record_key, i.record_hash, i.type_code, i.device_code, i.source_code,
               i.source_version, i.start_at, i.end_at, 'millisecond', coalesce(i.payload, '{}'), i.native_id,
               i.record_version, i.start_ms, i.end_ms
          FROM input i
        ON CONFLICT (source_file_id, record_key) DO NOTHING
        RETURNING id, record_key),
    observed AS (
        INSERT INTO health.observations (subject_key, semantic_key, metric, value_num, value_text, unit, raw_unit,
                                         unit_status, origin, quality_status, start_at, end_at, time_precision,
                                         is_preferred, device_code, source_code, flags, evidence_domain,
                                         ingest_source, version, start_epoch_ms, end_epoch_ms)
        SELECT v_batch.subject_key, i.semantic_key, i.metric, i.value_num, i.value_text, i.unit, i.raw_unit,
               i.unit_status, 'device', 'valid', i.start_at, i.end_at, 'millisecond', true, i.device_code,
               i.source_code, coalesce(i.flags, '{}'), 'wellbeing', 'apple_health_sync', i.record_version,
               i.start_ms, i.end_ms
          FROM input i
         WHERE i.metric IS NOT NULL
        ON CONFLICT (subject_key, semantic_key) DO NOTHING
        RETURNING id, semantic_key),
    linked AS (
        INSERT INTO health.observation_sources (observation_id, record_id, subject_key)
        SELECT o.id, r.id, v_batch.subject_key
          FROM observed o JOIN input i ON i.semantic_key = o.semantic_key JOIN records r ON r.record_key = i.record_key
        RETURNING observation_id)
    SELECT (SELECT count(*) FROM records), (SELECT count(*) FROM linked),
           (SELECT count(*) FROM input WHERE metric IS NOT NULL) - (SELECT count(*) FROM observed)
      INTO v_records, v_observed, v_repeated;

    -- Replacements: per measurement (source, sync identity) only the highest sync version
    -- (then the newest observation) stays preferred.
    WITH touched AS (
        SELECT DISTINCT r.source_code, r.native_id
          FROM jsonb_to_recordset(p_records) AS r(source_code TEXT, native_id TEXT)
         WHERE r.native_id IS NOT NULL),
    candidates AS (
        SELECT o.id, sr.source_code, sr.native_id, sr.record_version
          FROM touched t
          JOIN health.source_records sr ON sr.subject_key = v_batch.subject_key AND sr.native_id = t.native_id
                                       AND sr.source_code = t.source_code
          JOIN health.observation_sources os ON os.record_id = sr.id
          JOIN health.observations o ON o.id = os.observation_id AND o.ingest_source = 'apple_health_sync'
                                    AND o.is_preferred),
    ranked AS (
        SELECT id, row_number() OVER (PARTITION BY source_code, native_id
                                      ORDER BY record_version DESC NULLS LAST, id DESC) AS rank
          FROM candidates),
    marked AS (
        UPDATE health.observations o SET is_preferred = false, flags = o.flags || '{"superseded": true}'
          FROM ranked k WHERE k.id = o.id AND k.rank > 1
        RETURNING o.id)
    SELECT count(*), array_agg(id) INTO v_superseded, v_replaced FROM marked;

    -- Deletions in Apple Health: the observation stays, not preferred, flagged.
    WITH marked AS (
        UPDATE health.observations o
           SET is_preferred = false, flags = o.flags || '{"deleted_in_source": true}'
         WHERE o.subject_key = v_batch.subject_key AND o.ingest_source = 'apple_health_sync'
           AND o.semantic_key IN (SELECT jsonb_array_elements_text(p_deletions))
           AND NOT (o.flags ? 'deleted_in_source')
        RETURNING o.id)
    SELECT count(*), array_agg(id) INTO v_deleted, v_removed FROM marked;

    -- The days to rebuild, recorded in this transaction: new, replaced and deleted observations.
    PERFORM device_sync.mark_rebuild_days(
        ARRAY(SELECT os.observation_id FROM health.source_records sr
                JOIN health.observation_sources os ON os.record_id = sr.id
               WHERE sr.source_file_id = v_file)
        || coalesce(v_replaced, '{}') || coalesce(v_removed, '{}'));

    v_counts := jsonb_build_object('records', v_records, 'observations', v_observed, 'repeated', v_repeated,
                                   'superseded', v_superseded, 'deleted', v_deleted,
                                   'deletions', jsonb_array_length(p_deletions));
    INSERT INTO device_sync.batch_imports (batch_pk, subject_key, status, source_file_id, counts, imported_by)
    VALUES (p_batch, v_batch.subject_key, 'imported', v_file, v_counts, p_actor);
    RETURN v_counts || jsonb_build_object('status', 'imported', 'subject_key', v_batch.subject_key);
END
$$;

-- ---- 3. Failed batches again ------------------------------------------------------------------------
CREATE FUNCTION device_sync.retry_failed() RETURNS BIGINT
    LANGUAGE sql SECURITY DEFINER
    SET search_path = pg_catalog, device_sync
AS $$
    WITH removed AS (DELETE FROM device_sync.batch_imports WHERE status = 'failed' RETURNING 1)
    SELECT count(*) FROM removed
$$;

-- ---- 4. Job requests: refresh_wellbeing also for activity --------------------------------------------
CREATE OR REPLACE FUNCTION ops.request_job(
    p_job_id      UUID,
    p_kind        TEXT,
    p_subject_key TEXT,
    p_params      JSONB,
    p_actor       TEXT,
    p_reason      TEXT
) RETURNS ops.jobs
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, ops
AS $$
DECLARE
    v_params JSONB := COALESCE(p_params, '{}'::jsonb);
    v_reason TEXT := btrim(p_reason);
    v_start  DATE;
    v_end    DATE;
    v_row    ops.jobs;
BEGIN
    IF p_job_id IS NULL OR p_kind IS NULL
       OR p_kind NOT IN ('database_check', 'validate_clinical', 'import_clinical', 'refresh_wellbeing')
       OR p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320
       OR v_reason IS NULL OR length(v_reason) NOT BETWEEN 5 AND 500
       OR jsonb_typeof(v_params) <> 'object' OR octet_length(v_params::text) > 1024
       OR (p_subject_key IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM health.subjects s WHERE s.subject_key = p_subject_key)) THEN
        RAISE EXCEPTION 'invalid job request' USING ERRCODE = '22023';
    END IF;

    IF p_kind = 'database_check' AND (p_subject_key IS NOT NULL OR v_params <> '{}'::jsonb) THEN
        RAISE EXCEPTION 'database_check takes no subject or parameters' USING ERRCODE = '22023';
    ELSIF p_kind IN ('validate_clinical', 'import_clinical') AND v_params <> '{}'::jsonb THEN
        RAISE EXCEPTION '% takes no parameters', p_kind USING ERRCODE = '22023';
    ELSIF p_kind = 'refresh_wellbeing' THEN
        IF p_subject_key IS NULL
           OR jsonb_typeof(v_params -> 'metric') IS DISTINCT FROM 'string'
           OR v_params ->> 'metric' NOT IN ('all', 'sleep', 'weight', 'blood_pressure', 'heart_rate', 'spo2',
                                          'activity')
           OR EXISTS (SELECT 1 FROM jsonb_object_keys(v_params) k WHERE k NOT IN ('metric', 'start', 'end'))
           OR (v_params ? 'start') <> (v_params ? 'end') THEN
            RAISE EXCEPTION 'invalid refresh_wellbeing request' USING ERRCODE = '22023';
        END IF;
        IF v_params ? 'start' THEN
            IF coalesce(v_params ->> 'start', '') !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
               OR coalesce(v_params ->> 'end', '') !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' THEN
                RAISE EXCEPTION 'refresh range must be YYYY-MM-DD dates' USING ERRCODE = '22023';
            END IF;
            BEGIN
                v_start := (v_params ->> 'start')::date;
                v_end   := (v_params ->> 'end')::date;
            EXCEPTION WHEN others THEN
                RAISE EXCEPTION 'refresh range must be valid dates' USING ERRCODE = '22023';
            END;
            IF v_start > v_end OR v_end - v_start > 3660 THEN
                RAISE EXCEPTION 'refresh range must be 1 to 3661 days' USING ERRCODE = '22023';
            END IF;
        END IF;
    END IF;

    PERFORM pg_advisory_xact_lock(ops.lock_id('ops_queue'));
    SELECT * INTO v_row FROM ops.jobs WHERE id = p_job_id;
    IF FOUND THEN
        IF v_row.kind <> p_kind OR v_row.subject_key IS DISTINCT FROM p_subject_key
           OR v_row.params <> v_params OR v_row.requested_by <> p_actor OR v_row.reason <> v_reason THEN
            RAISE EXCEPTION 'request identity conflict' USING ERRCODE = '23505';
        END IF;
        RETURN v_row;
    END IF;
    IF (SELECT count(*) FROM ops.jobs WHERE state IN ('queued', 'running')) >= 4 THEN
        RAISE EXCEPTION 'operation queue is full' USING ERRCODE = '53400';
    END IF;
    INSERT INTO ops.jobs (id, kind, subject_key, params, requested_by, reason)
    VALUES (p_job_id, p_kind, p_subject_key, v_params, p_actor, v_reason)
    RETURNING * INTO v_row;
    INSERT INTO ops.job_events (job_id, event, actor, reason) VALUES (p_job_id, 'queued', p_actor, v_reason);
    RETURN v_row;
END
$$;

-- ---- 5. Existing data ---------------------------------------------------------------------------------
SELECT device_sync.mark_rebuild_days(ARRAY(SELECT id FROM health.observations
                                            WHERE ingest_source = 'apple_health_sync'));
DELETE FROM wellbeing.activity_hour_evidence e USING wellbeing.activity_sources s
 WHERE (s.subject_key, s.source_key) = (e.subject_key, e.source_key) AND s.method_version = 'apple-health-sync-v1';
DELETE FROM wellbeing.activity_day_evidence e USING wellbeing.activity_sources s
 WHERE (s.subject_key, s.source_key) = (e.subject_key, e.source_key) AND s.method_version = 'apple-health-sync-v1';

-- ---- 6. Privileges --------------------------------------------------------------------------------------
REVOKE ALL ON FUNCTION device_sync.rebuild_target(TEXT), device_sync.mark_rebuild_days(BIGINT[]),
                       device_sync.retry_failed() FROM PUBLIC;
GRANT SELECT, DELETE ON device_sync.rebuild_days TO health_stats_writer;
GRANT EXECUTE ON FUNCTION device_sync.retry_failed() TO health_stats_writer;
