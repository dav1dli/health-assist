-- =====================================================================================
-- 018_sync_identity_per_type.sql — a sync identifier is unique per sample type only
-- =====================================================================================
-- Runs as health_migrator inside one transaction started by the migration runner.
-- Rules: docs/reference/wellbeing.md §2.4.
--
-- Some apps write one measurement as several Apple Health samples of different types with the
-- same sync identifier and version (a scale: weight, body fat, BMI). import_batch() compared
-- identifiers across types, so one of them wrongly replaced the others.
--
-- 1. import_batch() replaces only samples of the same type. Same signature and grants.
-- 2. Observations hidden by the old rule are preferred again and their days are marked for a
--    rebuild. Real replacements and deletions stay as they are.
--
-- Bundles: no table changes (LAYOUT_COMPATIBLE_MIGRATIONS).

-- ---- 1. Import -------------------------------------------------------------------------------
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

    -- Replacements: per measurement (source, sample type, sync identity) only the highest sync
    -- version (then the newest observation) stays preferred. The type belongs to the identity: an
    -- app may write one weigh-in as weight, body fat and BMI samples with one sync identifier.
    WITH touched AS (
        SELECT DISTINCT r.source_code, r.type_code, r.native_id
          FROM jsonb_to_recordset(p_records) AS r(source_code TEXT, type_code TEXT, native_id TEXT)
         WHERE r.native_id IS NOT NULL),
    candidates AS (
        SELECT o.id, sr.source_code, sr.type_code, sr.native_id, sr.record_version
          FROM touched t
          JOIN health.source_records sr ON sr.subject_key = v_batch.subject_key AND sr.native_id = t.native_id
                                       AND sr.source_code = t.source_code AND sr.type_code = t.type_code
          JOIN health.observation_sources os ON os.record_id = sr.id
          JOIN health.observations o ON o.id = os.observation_id AND o.ingest_source = 'apple_health_sync'
                                    AND o.is_preferred),
    ranked AS (
        SELECT id, row_number() OVER (PARTITION BY source_code, type_code, native_id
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

-- ---- 2. Existing data ------------------------------------------------------------------------
-- Wrongly hidden: marked superseded, not deleted, although no sample of the same source, type
-- and identifier has a higher version (or the same version and a newer import).
WITH ranked AS (
    SELECT o.id, o.flags,
           row_number() OVER (PARTITION BY o.subject_key, sr.source_code, sr.type_code, sr.native_id
                              ORDER BY sr.record_version DESC NULLS LAST, o.id DESC) AS rank
      FROM health.observations o
      JOIN health.observation_sources os ON os.observation_id = o.id
      JOIN health.source_records sr ON sr.id = os.record_id
     WHERE o.ingest_source = 'apple_health_sync' AND sr.native_id IS NOT NULL),
restored AS (
    UPDATE health.observations o SET is_preferred = true, flags = o.flags - 'superseded'
      FROM ranked r
     WHERE r.id = o.id AND r.rank = 1 AND NOT o.is_preferred
       AND r.flags ? 'superseded' AND NOT r.flags ? 'deleted_in_source'
    RETURNING o.id)
SELECT device_sync.mark_rebuild_days(ARRAY(SELECT id FROM restored));
