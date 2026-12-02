-- =====================================================================================
-- 012_profile_sex_waist.sql — biological sex in the profile; waist circumference
-- =====================================================================================
-- Runs as health_migrator inside one transaction started by the migration runner.
-- Design: docs/spec/clinical-stats.md §7.
--
-- 1. profile.attributes: append-only, revisioned per subject like profile.entries; kind 'sex'
--    with value 'female', 'male' or NULL (unknown). The newest entry counts. Used for
--    sex-specific clinical thresholds (HDL, waist).
-- 2. wellbeing.add_body_measurement() accepts 'body_composition.waist_circumference' (cm,
--    at most 300); everything else unchanged.
--
-- Bundles: profile.attributes is a new carried table (TABLE_ADDING_MIGRATIONS); no column of an
-- existing carried table changes (waist entries are ordinary manual observations).

-- ---- 1. Attributes ------------------------------------------------------------------------------
CREATE TABLE profile.attributes (
    revision    BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    subject_key TEXT NOT NULL REFERENCES health.subjects,
    kind        TEXT NOT NULL CHECK (kind IN ('sex')),
    value       TEXT CHECK (value IN ('female', 'male')),
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    recorded_by TEXT NOT NULL CHECK (length(recorded_by) BETWEEN 1 AND 320)
);
COMMENT ON TABLE profile.attributes IS 'Profile attributes (biological sex), append-only; the newest entry per kind counts';
CREATE INDEX attributes_subject ON profile.attributes (subject_key, kind, revision DESC);

CREATE FUNCTION profile.set_attribute(p_subject_key TEXT, p_kind TEXT, p_value TEXT, p_actor TEXT) RETURNS profile.attributes
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, profile
AS $$
DECLARE v_row profile.attributes;
BEGIN
    IF p_subject_key IS NULL OR NOT EXISTS (SELECT 1 FROM health.subjects s WHERE s.subject_key = p_subject_key)
       OR p_kind IS DISTINCT FROM 'sex' OR (p_value IS NOT NULL AND p_value NOT IN ('female', 'male'))
       OR p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320 THEN
        RAISE EXCEPTION 'invalid profile attribute' USING ERRCODE = '22023';
    END IF;
    INSERT INTO profile.attributes (subject_key, kind, value, recorded_by)
    VALUES (p_subject_key, p_kind, p_value, p_actor)
    RETURNING * INTO v_row;
    RETURN v_row;
END
$$;

-- ---- 2. Waist circumference -------------------------------------------------------------------
CREATE OR REPLACE FUNCTION wellbeing.add_body_measurement(
    p_subject_key TEXT,
    p_metric      TEXT,
    p_day         DATE,
    p_value       NUMERIC,
    p_actor       TEXT
) RETURNS TABLE (status TEXT, observation_id BIGINT, entered_at TIMESTAMPTZ)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, health, wellbeing
AS $$
DECLARE
    v_unit     TEXT;
    v_max      NUMERIC;
    v_now      TIMESTAMPTZ := now();
    v_entry    UUID := gen_random_uuid();
    v_payload  JSONB;
    v_text     TEXT;
    v_hash     TEXT;
    v_file     BIGINT;
    v_record   BIGINT;
    v_obs      BIGINT;
BEGIN
    v_unit := CASE p_metric
        WHEN 'body_weight' THEN 'kg'
        WHEN 'body_composition.muscle_mass' THEN 'kg'
        WHEN 'body_composition.fat_percentage' THEN '%'
        WHEN 'body_composition.total_body_water_percentage' THEN '%'
        WHEN 'body_composition.waist_circumference' THEN 'cm'
    END;
    v_max := CASE v_unit WHEN 'kg' THEN 1000 WHEN 'cm' THEN 300 ELSE 100 END;
    IF p_subject_key IS NULL OR NOT EXISTS (SELECT 1 FROM health.subjects s WHERE s.subject_key = p_subject_key)
       OR v_unit IS NULL OR p_day IS NULL OR p_day < DATE '1900-01-01' OR p_day > CURRENT_DATE + 1
       OR p_value IS NULL OR p_value::text IN ('NaN', 'Infinity', '-Infinity')
       OR p_value <= 0 OR p_value > v_max OR p_value <> round(p_value, 2)
       OR p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320 THEN
        RETURN QUERY SELECT 'invalid'::TEXT, NULL::BIGINT, NULL::TIMESTAMPTZ;
        RETURN;
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('body_measurements'));

    v_payload := jsonb_build_object('entry', 'manual', 'entry_id', v_entry::text, 'metric', p_metric,
                                    'value', p_value::text, 'unit', v_unit, 'day', p_day::text,
                                    'entered_by', p_actor, 'entered_at', v_now);
    v_text := v_payload::text;
    v_hash := encode(sha256(convert_to(v_text, 'UTF8')), 'hex');

    INSERT INTO health.source_files (subject_key, path, sha256, bytes, kind, evidence_domain, ingest_source,
                                     source_status, record_count)
    VALUES (p_subject_key, 'manual/' || v_entry::text, v_hash, octet_length(v_text), 'manual entry', 'wellbeing',
            'manual_entry', 'manual_entry', 1)
    RETURNING id INTO v_file;
    INSERT INTO health.source_records (subject_key, source_file_id, record_key, record_hash, type_code, device_code,
                                       source_code, collection_date, time_precision, payload, record_index)
    VALUES (p_subject_key, v_file, 'entry', v_hash, 'manual entry', 'manual', 'manual', p_day, 'day', v_payload, 0)
    RETURNING id INTO v_record;
    INSERT INTO health.observations (subject_key, semantic_key, metric, value_num, qualifier, unit, raw_unit,
                                     unit_status, origin, quality_status, collection_date, time_precision,
                                     is_preferred, device_code, source_code, flags, evidence_domain, ingest_source)
    VALUES (p_subject_key, v_hash, p_metric, p_value, '=', v_unit, v_unit, 'confirmed', 'manual', 'valid', p_day,
            'day', true, 'manual', 'manual', jsonb_build_object('entered_by', p_actor, 'entered_at', v_now),
            'wellbeing', 'manual_entry')
    RETURNING id INTO v_obs;
    INSERT INTO health.observation_sources (observation_id, record_id, subject_key)
    VALUES (v_obs, v_record, p_subject_key);
    RETURN QUERY SELECT 'saved'::TEXT, v_obs, v_now;
END
$$;


-- ---- 3. Grants --------------------------------------------------------------------------------
REVOKE ALL ON FUNCTION profile.set_attribute(TEXT, TEXT, TEXT, TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION profile.set_attribute(TEXT, TEXT, TEXT, TEXT) TO health_web_write;
GRANT SELECT ON profile.attributes TO health_web_read, health_web_write, health_agent;
