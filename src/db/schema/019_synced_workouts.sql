-- =====================================================================================
-- 019_synced_workouts.sql — workouts from the Apple Health sync; workout totals per day
-- =====================================================================================
-- Runs as health_migrator inside one transaction started by the migration runner.
-- Rules: docs/reference/wellbeing.md §2.4, §4.8.
--
-- A synced workout is an observation 'activity.workout' (value_text = its type), so
-- replacements and deletions work as for every other sample; the worker rebuilds the rows of
-- wellbeing.activity_workouts from it (device_sync/activity.py).
--
-- 1. device_sync.rebuild_target() knows the metric.
-- 2. activity_workouts.activity accepts any snake_case type, not only the seven of the export.
-- 3. View wellbeing.workout_days: workouts and active time per series and day.
-- 4. The worker may write activity_workouts.
-- 5. Workouts synced before this migration were kept as records only: they become
--    observations, and their days are marked for a rebuild.
--
-- Bundles: no column of a carried table changes (LAYOUT_COMPATIBLE_MIGRATIONS). A bundle with
-- other workout types than the seven loads only into a database at 019 or later.

-- ---- 1. Rebuild target ----------------------------------------------------------------------
CREATE OR REPLACE FUNCTION device_sync.rebuild_target(p_metric TEXT) RETURNS TEXT
    LANGUAGE sql IMMUTABLE
    SET search_path = pg_catalog
AS $$
    SELECT CASE
        WHEN p_metric IN ('sleep.session', 'sleep.stage') THEN 'sleep'
        WHEN p_metric = 'body_weight' THEN 'weight'
        WHEN p_metric IN ('heart_rate.dynamic', 'heart_rate.resting') THEN 'heart_rate'
        WHEN p_metric = 'oxygen_saturation' THEN 'spo2'
        WHEN p_metric IN ('blood_pressure.systolic', 'blood_pressure.diastolic') THEN 'blood_pressure'
        WHEN p_metric IN ('activity.steps', 'activity.move', 'activity.exercise', 'activity.workout') THEN 'activity'
    END
$$;

-- ---- 2. Workout types -----------------------------------------------------------------------
DO $$
DECLARE
    v_names TEXT[];
BEGIN
    SELECT array_agg(conname) INTO v_names FROM pg_constraint
     WHERE conrelid = 'wellbeing.activity_workouts'::regclass AND contype = 'c'
       AND pg_get_constraintdef(oid) LIKE '%unclassified%';
    IF coalesce(array_length(v_names, 1), 0) <> 1 THEN
        RAISE EXCEPTION 'expected one activity check on activity_workouts, found %', v_names;
    END IF;
    EXECUTE format('ALTER TABLE wellbeing.activity_workouts DROP CONSTRAINT %I', v_names[1]);
END
$$;
ALTER TABLE wellbeing.activity_workouts ADD CONSTRAINT activity_workouts_activity_name
    CHECK (activity ~ '^[a-z][a-z0-9_]{0,59}$');

-- ---- 3. Totals per day ------------------------------------------------------------------------
-- Workouts shorter than 2 minutes are not counted (they are hidden from lists too).
CREATE VIEW wellbeing.workout_days AS
    SELECT w.subject_key, w.source_key, w.day, count(*) AS workouts, sum(w.duration_ms) AS duration_ms,
           '{}'::text[] AS flags, NULL::timestamptz AS refreshed_at
      FROM wellbeing.activity_workouts w
     WHERE w.duration_ms IS NULL OR w.duration_ms >= 120000
     GROUP BY w.subject_key, w.source_key, w.day;
COMMENT ON VIEW wellbeing.workout_days IS 'Workouts and their active time per activity series and day';

-- ---- 4. Privileges ----------------------------------------------------------------------------
GRANT SELECT ON wellbeing.workout_days TO health_web_read;
GRANT SELECT, INSERT, DELETE ON wellbeing.activity_workouts TO health_stats_writer;

-- ---- 5. Existing records -----------------------------------------------------------------------
-- In import order, as the newest import wins between equal versions. A workout deleted on the
-- phone before this migration cannot be recognised here (deletions name observations).
WITH source AS (
    SELECT DISTINCT ON (r.subject_key, lower(r.record_key)) r.*,
           encode(sha256(convert_to('apple_health_sync:' || lower(r.record_key), 'UTF8')), 'hex') AS semantic_key
      FROM health.source_records r
      JOIN health.source_files f ON f.id = r.source_file_id AND f.ingest_source = 'apple_health_sync'
     WHERE r.type_code = 'HKWorkoutTypeIdentifier' AND jsonb_typeof(r.payload -> 'workout') = 'object'
     ORDER BY r.subject_key, lower(r.record_key), r.id),
added AS (
    INSERT INTO health.observations (subject_key, semantic_key, metric, value_text, unit, unit_status, origin,
                                     quality_status, start_at, end_at, time_precision, device_code, source_code,
                                     evidence_domain, ingest_source, version, start_epoch_ms, end_epoch_ms)
    SELECT s.subject_key, s.semantic_key, 'activity.workout',
           coalesce(nullif(left(s.payload -> 'workout' ->> 'activityType', 200), ''), 'other'), 'interval', 'confirmed',
           'device', 'valid', s.start_at, s.end_at, s.time_precision, s.device_code, s.source_code, 'wellbeing',
           'apple_health_sync', s.record_version, s.start_epoch_ms, s.end_epoch_ms
      FROM source s ORDER BY s.id
    ON CONFLICT (subject_key, semantic_key) DO NOTHING
    RETURNING id, subject_key, semantic_key)
INSERT INTO health.observation_sources (observation_id, record_id, subject_key)
SELECT a.id, s.id, a.subject_key FROM added a JOIN source s USING (subject_key, semantic_key);

WITH ranked AS (
    SELECT o.id, row_number() OVER (PARTITION BY o.subject_key, sr.source_code, sr.native_id
                                    ORDER BY sr.record_version DESC NULLS LAST, o.id DESC) AS rank
      FROM health.observations o
      JOIN health.observation_sources os ON os.observation_id = o.id
      JOIN health.source_records sr ON sr.id = os.record_id
     WHERE o.metric = 'activity.workout' AND o.ingest_source = 'apple_health_sync' AND sr.native_id IS NOT NULL)
UPDATE health.observations o SET is_preferred = false, flags = o.flags || '{"superseded": true}'
  FROM ranked r WHERE r.id = o.id AND r.rank > 1;

SELECT device_sync.mark_rebuild_days(ARRAY(
    SELECT id FROM health.observations WHERE metric = 'activity.workout' AND ingest_source = 'apple_health_sync'));
