-- =====================================================================================
-- 015_device_sync_import.sql — import of stored PulsHealth batches into wellbeing data
-- =====================================================================================
-- Runs as health_migrator inside one transaction started by the migration runner.
-- Design: docs/spec/apple-health-sync.md §8; rules: docs/reference/wellbeing.md §2.4.
--
-- 1. ingest_source 'apple_health_sync' on every table that checks the ingest source.
-- 2. Flag 'sessions_from_stages' (sleep nights whose sessions were built from stage samples).
-- 3. Lock 'device_sync_import'; an index for the sync-identifier lookup.
-- 4. device_sync.batch_imports: one row per batch once imported (or failed for good).
-- 5. device_sync.import_batch(): stores one batch's samples as one source file, source records
--    and wellbeing observations, then applies Apple Health replacements (a newer sync version of
--    the same measurement) and deletions by marking observations not preferred. Raw rows are
--    never changed or removed. device_sync.fail_batch() records a batch that cannot be imported.
-- 6. Grants: the job worker (health_stats_writer) reads batch bodies, calls the two functions
--    and rebuilds the Apple Health activity series (DML on the activity tables).
--
-- Bundles: device_sync.batch_imports is a new carried table (TABLE_ADDING_MIGRATIONS); no
-- column of an existing carried table changes. A bundle holding apple_health_sync rows loads
-- only into a database at 015 or later.

-- ---- 1. ingest_source 'apple_health_sync' -------------------------------------------------
-- 004 named five of the constraints; the two tables it created carry inline (unnamed) ones.
DO $$
DECLARE
    v_table TEXT;
    v_names TEXT[];
BEGIN
    FOREACH v_table IN ARRAY ARRAY['health.source_files', 'health.observations', 'health.quality_issues',
                                   'wellbeing.weight_days', 'wellbeing.bp_measurements',
                                   'wellbeing.resting_heart_rate_days', 'wellbeing.spo2_days'] LOOP
        SELECT array_agg(conname) INTO v_names FROM pg_constraint
         WHERE conrelid = v_table::regclass AND contype = 'c'
           AND pg_get_constraintdef(oid) LIKE '%ingest_source%manual_entry%';
        IF coalesce(array_length(v_names, 1), 0) <> 1 THEN
            RAISE EXCEPTION 'expected one ingest_source check on %, found %', v_table, v_names;
        END IF;
        EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', v_table, v_names[1]);
        EXECUTE format('ALTER TABLE %s ADD CONSTRAINT %I CHECK (ingest_source IN '
                       '(''reviewed_medical'', ''huawei_health_export'', ''manual_entry'', ''apple_health_sync''))',
                       v_table, split_part(v_table, '.', 2) || '_ingest_source_known');
    END LOOP;
END
$$;

-- ---- 2. Flag vocabulary ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION wellbeing.valid_flags(p_flags TEXT[]) RETURNS BOOLEAN
    LANGUAGE sql IMMUTABLE
    SET search_path = pg_catalog
AS $$
    SELECT p_flags IS NOT NULL
       AND array_position(p_flags, NULL) IS NULL
       AND p_flags <@ ARRAY[
           -- derivation defaults and hints (wellbeing.md §3.7)
           'partial', 'overlap_resolved', 'tie_averaged', 'tie_resolved', 'offset_assumed', 'split_at_midnight',
           'unit_defaulted', 'low_coverage', 'inputs_discarded', 'sessions_from_stages',
           -- activity import quality flags (legacy quality_flags vocabulary)
           'conflicting_snapshots', 'missing_or_invalid_source_value',
           'source_merged_fields', 'source_merged_steps', 'source_merged_calorie'
       ]::TEXT[]
$$;

-- ---- 3. Lock and index ------------------------------------------------------------------------
INSERT INTO ops.lock_ids (name, lock_id, purpose) VALUES
    ('device_sync_import', 72419343, 'import of stored device sync batches');

-- Replacement lookup: the records of one measurement (sync identifier) of a subject.
CREATE INDEX source_records_native ON health.source_records (subject_key, native_id)
    WHERE native_id IS NOT NULL;

-- ---- 4. Imported batches --------------------------------------------------------------------------
CREATE TABLE device_sync.batch_imports (
    batch_pk       BIGINT PRIMARY KEY REFERENCES device_sync.batches,
    subject_key    TEXT NOT NULL REFERENCES health.subjects,
    status         TEXT NOT NULL CHECK (status IN ('imported', 'failed')),
    source_file_id BIGINT,
    counts         JSONB NOT NULL DEFAULT '{}'
                   CHECK (jsonb_typeof(counts) = 'object' AND octet_length(counts::text) <= 16384),
    error_code     TEXT CHECK (error_code ~ '^[a-z][a-z_]{0,59}$'),
    imported_by    TEXT NOT NULL CHECK (length(imported_by) BETWEEN 1 AND 320),
    imported_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (source_file_id, subject_key) REFERENCES health.source_files (id, subject_key),
    CHECK ((status = 'imported') = (source_file_id IS NOT NULL)),
    CHECK ((status = 'failed') = (error_code IS NOT NULL))
);
COMMENT ON TABLE device_sync.batch_imports IS 'A device sync batch imported into wellbeing data (or failed for good)';

-- ---- 5. Import functions -----------------------------------------------------------------------------
-- p_records: one object per sample, already normalized by the importer (device_sync/importer.py):
--   record_key (Apple Health UUID), record_hash, type_code, device_code, source_code,
--   source_version, start_at, end_at, start_ms, end_ms, native_id (sync identity),
--   record_version (sync version), payload (object), and for a mapped type the observation:
--   semantic_key, metric, value_num, value_text, unit, raw_unit, unit_status, flags.
-- p_deletions: semantic keys of deleted samples.
CREATE FUNCTION device_sync.import_batch(p_batch BIGINT, p_records JSONB, p_deletions JSONB, p_actor TEXT)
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
    v_changed     JSONB;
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
    SELECT count(*) INTO v_superseded FROM marked;

    -- Deletions in Apple Health: the observation stays, not preferred, flagged.
    WITH marked AS (
        UPDATE health.observations o
           SET is_preferred = false, flags = o.flags || '{"deleted_in_source": true}'
         WHERE o.subject_key = v_batch.subject_key AND o.ingest_source = 'apple_health_sync'
           AND o.semantic_key IN (SELECT jsonb_array_elements_text(p_deletions))
           AND NOT (o.flags ? 'deleted_in_source')
        RETURNING o.metric, o.start_at, o.end_at)
    SELECT coalesce(sum(n), 0), coalesce(jsonb_object_agg(metric, jsonb_build_array(first, last)), '{}')
      INTO v_deleted, v_changed
      FROM (SELECT metric, min(start_at) AS first, max(coalesce(end_at, start_at)) AS last, count(*) AS n
              FROM marked GROUP BY metric) m;

    v_counts := jsonb_build_object('records', v_records, 'observations', v_observed, 'repeated', v_repeated,
                                   'superseded', v_superseded, 'deleted', v_deleted,
                                   'deletions', jsonb_array_length(p_deletions));
    INSERT INTO device_sync.batch_imports (batch_pk, subject_key, status, source_file_id, counts, imported_by)
    VALUES (p_batch, v_batch.subject_key, 'imported', v_file, v_counts, p_actor);
    RETURN v_counts || jsonb_build_object('status', 'imported', 'subject_key', v_batch.subject_key,
                                          'deleted_ranges', v_changed);
END
$$;

CREATE FUNCTION device_sync.fail_batch(p_batch BIGINT, p_error_code TEXT, p_actor TEXT) RETURNS BOOLEAN
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, device_sync
AS $$
DECLARE
    v_subject TEXT;
BEGIN
    SELECT b.subject_key INTO v_subject FROM device_sync.batches b WHERE b.id = p_batch;
    IF NOT FOUND OR p_error_code IS NULL OR p_error_code !~ '^[a-z][a-z_]{0,59}$'
       OR p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320 THEN
        RAISE EXCEPTION 'invalid failure record' USING ERRCODE = '22023';
    END IF;
    INSERT INTO device_sync.batch_imports (batch_pk, subject_key, status, error_code, imported_by)
    VALUES (p_batch, v_subject, 'failed', p_error_code, p_actor)
    ON CONFLICT (batch_pk) DO NOTHING;
    RETURN FOUND;
END
$$;

-- ---- 6. Privileges ------------------------------------------------------------------------------------
REVOKE ALL ON FUNCTION device_sync.import_batch(BIGINT, JSONB, JSONB, TEXT),
                       device_sync.fail_batch(BIGINT, TEXT, TEXT) FROM PUBLIC;
GRANT USAGE ON SCHEMA device_sync TO health_stats_writer;
GRANT SELECT (id, connection_id, subject_key, batch_id, received_at, body_gzip) ON device_sync.batches
    TO health_stats_writer;
GRANT SELECT ON device_sync.batch_imports TO health_stats_writer, health_web_read, health_web_write;
GRANT EXECUTE ON FUNCTION device_sync.import_batch(BIGINT, JSONB, JSONB, TEXT),
                          device_sync.fail_batch(BIGINT, TEXT, TEXT) TO health_stats_writer;
-- Apple Health activity series are rebuilt from observations by the worker (device_sync/activity.py).
GRANT INSERT, UPDATE, DELETE ON wellbeing.activity_sources, wellbeing.activity_days, wellbeing.activity_day_evidence,
                                wellbeing.activity_hours, wellbeing.activity_hour_evidence TO health_stats_writer;
