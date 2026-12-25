-- =====================================================================================
-- 017_bp_time_pairing.sql — blood pressure readings whose two values are separate samples
-- =====================================================================================
-- Runs as health_migrator inside one transaction started by the migration runner.
-- Rules: docs/reference/wellbeing.md §4.4 (method bp-v3).
--
-- Apple Health sends systolic and diastolic as two unlinked samples, possibly in different
-- batches, so they never share a source record.
--
-- 1. Flag 'paired_by_time': the reading was put together from two samples of the same source
--    app and device with the same start and end.
-- 2. wellbeing.validate_bp_measurement() also accepts such a pair, only for synced samples,
--    only with the flag and without a pulse. The same-record rule is unchanged.
-- 3. The days of synced blood pressure samples are marked for a rebuild.
--
-- Bundles: no carried table changes (LAYOUT_COMPATIBLE_MIGRATIONS).

-- ---- 1. Flag vocabulary ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION wellbeing.valid_flags(p_flags TEXT[]) RETURNS BOOLEAN
    LANGUAGE sql IMMUTABLE
    SET search_path = pg_catalog
AS $$
    SELECT p_flags IS NOT NULL
       AND array_position(p_flags, NULL) IS NULL
       AND p_flags <@ ARRAY[
           -- derivation defaults and hints (wellbeing.md §3.7)
           'partial', 'overlap_resolved', 'tie_averaged', 'tie_resolved', 'offset_assumed', 'split_at_midnight',
           'unit_defaulted', 'low_coverage', 'inputs_discarded', 'sessions_from_stages', 'paired_by_time',
           -- activity import quality flags (legacy quality_flags vocabulary)
           'conflicting_snapshots', 'missing_or_invalid_source_value',
           'source_merged_fields', 'source_merged_steps', 'source_merged_calorie'
       ]::TEXT[]
$$;

-- ---- 2. Pair evidence -------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION wellbeing.validate_bp_measurement() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog
AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM health.observations s
          JOIN health.observations d ON d.id = NEW.diastolic_id
          JOIN health.observation_sources ss ON ss.observation_id = s.id
          JOIN health.observation_sources ds ON ds.observation_id = d.id AND ds.record_id = ss.record_id
          JOIN health.source_records r ON r.id = ss.record_id
          JOIN health.source_files f ON f.id = r.source_file_id
         WHERE s.id = NEW.systolic_id AND s.subject_key = NEW.subject_key AND d.subject_key = NEW.subject_key
           AND s.evidence_domain = 'wellbeing' AND d.evidence_domain = 'wellbeing' AND f.evidence_domain = 'wellbeing'
           AND s.metric = 'blood_pressure.systolic' AND d.metric = 'blood_pressure.diastolic'
           AND s.value_num = NEW.systolic AND d.value_num = NEW.diastolic
           AND (NEW.pulse_id IS NULL OR EXISTS (
                SELECT 1 FROM health.observations p
                  JOIN health.observation_sources ps ON ps.observation_id = p.id
                 WHERE p.id = NEW.pulse_id AND ps.record_id = r.id AND p.subject_key = NEW.subject_key
                   AND p.evidence_domain = 'wellbeing' AND p.metric = NEW.pulse_metric
                   AND p.value_num = NEW.pulse_value))
    ) AND NOT EXISTS (
        SELECT 1 FROM health.observations s
          JOIN health.observations d ON d.id = NEW.diastolic_id
         WHERE s.id = NEW.systolic_id AND s.subject_key = NEW.subject_key AND d.subject_key = NEW.subject_key
           AND 'paired_by_time' = ANY(NEW.flags) AND NEW.pulse_id IS NULL
           AND s.ingest_source = 'apple_health_sync' AND d.ingest_source = 'apple_health_sync'
           AND s.evidence_domain = 'wellbeing' AND d.evidence_domain = 'wellbeing'
           AND s.is_preferred AND d.is_preferred
           AND s.metric = 'blood_pressure.systolic' AND d.metric = 'blood_pressure.diastolic'
           AND s.value_num = NEW.systolic AND d.value_num = NEW.diastolic
           AND s.start_at = NEW.measured_at AND d.start_at = s.start_at AND d.end_at IS NOT DISTINCT FROM s.end_at
           AND d.device_code = s.device_code AND d.source_code = s.source_code
    ) THEN
        RAISE EXCEPTION 'invalid paired BP evidence' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;

-- ---- 3. Existing data ---------------------------------------------------------------------------
SELECT device_sync.mark_rebuild_days(ARRAY(
    SELECT id FROM health.observations
     WHERE ingest_source = 'apple_health_sync'
       AND metric IN ('blood_pressure.systolic', 'blood_pressure.diastolic')));
