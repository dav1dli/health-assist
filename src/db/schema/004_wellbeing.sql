-- =====================================================================================
-- 004_wellbeing.sql — wellbeing slice: refresh targets, manual body measurements, reads
-- =====================================================================================
-- Runs as health_migrator inside one transaction started by the migration runner.
--
-- 1. Lock registry: spo2_refresh and body_measurements.
-- 2. ingest_source gains 'manual_entry' (manual body measurements, wellbeing.md §8) on
--    every table that records it. Only CHECK constraints widen; no column changes.
-- 3. Flag vocabulary gains 'tie_resolved' (same-instant samples with different values:
--    the later-recorded one is used).
-- 4. ops.request_job accepts metric 'spo2' for refresh_wellbeing (same signature).
-- 5. New derived tables (rebuilt by the refresh, never carried in bundles):
--    wellbeing.resting_heart_rate_days, wellbeing.spo2_days, wellbeing.spo2_samples.
-- 6. Read indexes: derived-table series indexes no longer lead with method_version (a
--    refresh replaces rows whatever their method, so reads do not filter by method);
--    hourly activity gets per-source and per-day indexes.
-- 7. wellbeing.add_body_measurement(): SECURITY DEFINER manual entry of a body
--    measurement as a wellbeing observation with origin 'manual' and a provenance record
--    'manual entry' naming the actor.
-- 8. Grants.
--
-- Bundles: no column of a carried table changes (constraints widen, indexes are added,
-- the new tables are derived and not carried), so bundles keep the 001_baseline layout
-- (bundle/archive.py LAYOUT_COMPATIBLE_MIGRATIONS). A bundle exported from a database
-- holding manual entries needs a target at 004 or later to load ('manual_entry').

-- ---- 1. Lock registry ---------------------------------------------------------------
INSERT INTO ops.lock_ids (name, lock_id, purpose) VALUES
    ('spo2_refresh',      72419336, 'oxygen saturation stats refresh'),
    ('body_measurements', 72419337, 'manual body measurement entries');

-- ---- 2. ingest_source 'manual_entry' ------------------------------------------------
-- The 001 constraints are unnamed; find each by its definition (exactly one must match).
DO $$
DECLARE
    v_table TEXT;
    v_names TEXT[];
BEGIN
    FOREACH v_table IN ARRAY ARRAY['health.source_files', 'health.observations', 'health.quality_issues',
                                   'wellbeing.weight_days', 'wellbeing.bp_measurements'] LOOP
        SELECT array_agg(conname) INTO v_names FROM pg_constraint
         WHERE conrelid = v_table::regclass AND contype = 'c'
           AND pg_get_constraintdef(oid) LIKE '%ingest_source%huawei_health_export%';
        IF coalesce(array_length(v_names, 1), 0) <> 1 THEN
            RAISE EXCEPTION 'expected one ingest_source check on %, found %', v_table, v_names;
        END IF;
        EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', v_table, v_names[1]);
        EXECUTE format('ALTER TABLE %s ADD CONSTRAINT %I CHECK (ingest_source IN '
                       '(''reviewed_medical'', ''huawei_health_export'', ''manual_entry''))',
                       v_table, split_part(v_table, '.', 2) || '_ingest_source_known');
    END LOOP;
END
$$;

-- ---- 3. Flag vocabulary ---------------------------------------------------------------
-- Same signature; the CHECKs that call it keep working and accept one more flag.
CREATE OR REPLACE FUNCTION wellbeing.valid_flags(p_flags TEXT[]) RETURNS BOOLEAN
    LANGUAGE sql IMMUTABLE
    SET search_path = pg_catalog
AS $$
    SELECT p_flags IS NOT NULL
       AND array_position(p_flags, NULL) IS NULL
       AND p_flags <@ ARRAY[
           -- derivation defaults and hints (wellbeing.md §7)
           'partial', 'overlap_resolved', 'tie_averaged', 'tie_resolved', 'offset_assumed', 'split_at_midnight',
           'unit_defaulted',
           -- activity import quality flags (legacy quality_flags vocabulary)
           'conflicting_snapshots', 'missing_or_invalid_source_value',
           'source_merged_fields', 'source_merged_steps', 'source_merged_calorie'
       ]::TEXT[]
$$;

-- ---- 4. Job requests: refresh_wellbeing also for spo2 ----------------------------------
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
           OR v_params ->> 'metric' NOT IN ('all', 'sleep', 'weight', 'blood_pressure', 'heart_rate', 'spo2')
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

-- ---- 5. New derived tables ------------------------------------------------------------

-- Resting heart rate: one value per local day per series (the latest of the day).
CREATE TABLE wellbeing.resting_heart_rate_days (
    subject_key        TEXT NOT NULL REFERENCES health.subjects,
    day                DATE NOT NULL,
    source_key         TEXT NOT NULL CHECK (source_key ~ '^[a-f0-9]{64}$'),
    method_version     TEXT NOT NULL CHECK (length(method_version) BETWEEN 1 AND 120),
    device_code        TEXT NOT NULL CHECK (length(device_code) BETWEEN 1 AND 200),
    source_code        TEXT NOT NULL CHECK (length(source_code) BETWEEN 1 AND 200),
    ingest_source      TEXT NOT NULL CHECK (ingest_source IN ('reviewed_medical', 'huawei_health_export', 'manual_entry')),
    raw_unit           TEXT CHECK (length(raw_unit) <= 100),
    unit               TEXT NOT NULL DEFAULT 'bpm' CHECK (unit = 'bpm'),
    unit_basis         TEXT NOT NULL CHECK (unit_basis IN ('source', 'default')),
    value_num          NUMERIC NOT NULL CHECK (value_num > 0),
    observation_id     BIGINT NOT NULL,
    measured_at        TIMESTAMPTZ,
    utc_offset_minutes INTEGER CHECK (utc_offset_minutes BETWEEN -840 AND 840),
    offset_assumed     BOOLEAN NOT NULL DEFAULT false,
    sample_count       INTEGER NOT NULL CHECK (sample_count > 0),
    flags              TEXT[] NOT NULL DEFAULT '{}' CHECK (wellbeing.valid_flags(flags)),
    refreshed_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (subject_key, day, source_key, method_version),
    FOREIGN KEY (observation_id, subject_key) REFERENCES health.observations (id, subject_key),
    CHECK ((measured_at IS NULL) = (utc_offset_minutes IS NULL))
);
COMMENT ON TABLE wellbeing.resting_heart_rate_days IS 'Derived: resting heart rate (bpm) per local day per series (latest of the day)';
CREATE INDEX resting_heart_rate_days_source ON wellbeing.resting_heart_rate_days (subject_key, source_key, day);
CREATE INDEX resting_heart_rate_days_observation ON wellbeing.resting_heart_rate_days (observation_id, subject_key);

CREATE FUNCTION wellbeing.validate_resting_heart_rate() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog
AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM health.observations o
         WHERE o.id = NEW.observation_id AND o.subject_key = NEW.subject_key
           AND o.evidence_domain = 'wellbeing' AND o.metric = 'heart_rate.resting'
           AND o.value_num = NEW.value_num AND o.is_preferred AND o.quality_status = 'valid'
    ) THEN
        RAISE EXCEPTION 'invalid resting heart-rate evidence' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER validate_resting_heart_rate BEFORE INSERT OR UPDATE ON wellbeing.resting_heart_rate_days
    FOR EACH ROW EXECUTE FUNCTION wellbeing.validate_resting_heart_rate();

-- Oxygen saturation (SpO2, %): daily min/max/sum/count per series, like heart rate.
CREATE TABLE wellbeing.spo2_days (
    subject_key    TEXT NOT NULL REFERENCES health.subjects,
    day            DATE NOT NULL,
    source_key     TEXT NOT NULL CHECK (source_key ~ '^[a-f0-9]{64}$'),
    method_version TEXT NOT NULL CHECK (length(method_version) BETWEEN 1 AND 120),
    device_code    TEXT NOT NULL CHECK (length(device_code) BETWEEN 1 AND 200),
    source_code    TEXT NOT NULL CHECK (length(source_code) BETWEEN 1 AND 200),
    ingest_source  TEXT NOT NULL CHECK (ingest_source IN ('reviewed_medical', 'huawei_health_export', 'manual_entry')),
    raw_unit       TEXT CHECK (length(raw_unit) <= 100),
    unit           TEXT NOT NULL DEFAULT '%' CHECK (unit = '%'),
    unit_basis     TEXT NOT NULL CHECK (unit_basis IN ('source', 'default')),
    minimum        NUMERIC NOT NULL,
    maximum        NUMERIC NOT NULL,
    value_sum      NUMERIC NOT NULL,
    sample_count   INTEGER NOT NULL CHECK (sample_count > 0),
    excluded_count INTEGER NOT NULL CHECK (excluded_count >= 0),
    flags          TEXT[] NOT NULL DEFAULT '{}' CHECK (wellbeing.valid_flags(flags)),
    refreshed_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (subject_key, day, source_key, method_version),
    CHECK (minimum > 0 AND maximum >= minimum AND maximum <= 100 AND value_sum > 0)
);
COMMENT ON TABLE wellbeing.spo2_days IS 'Derived: daily oxygen saturation aggregates (%) per series';
CREATE INDEX spo2_days_source ON wellbeing.spo2_days (subject_key, source_key, day);

CREATE TABLE wellbeing.spo2_samples (
    subject_key        TEXT NOT NULL,
    day                DATE NOT NULL,
    source_key         TEXT NOT NULL,
    method_version     TEXT NOT NULL,
    measured_at        TIMESTAMPTZ NOT NULL,
    observation_id     BIGINT NOT NULL,
    value_num          NUMERIC NOT NULL CHECK (value_num > 0 AND value_num <= 100),
    utc_offset_minutes INTEGER NOT NULL CHECK (utc_offset_minutes BETWEEN -840 AND 840),
    offset_assumed     BOOLEAN NOT NULL DEFAULT false,
    PRIMARY KEY (subject_key, day, source_key, method_version, measured_at),
    FOREIGN KEY (subject_key, day, source_key, method_version)
        REFERENCES wellbeing.spo2_days (subject_key, day, source_key, method_version) ON DELETE CASCADE,
    FOREIGN KEY (observation_id, subject_key) REFERENCES health.observations (id, subject_key)
);
COMMENT ON TABLE wellbeing.spo2_samples IS 'Derived: oxygen saturation samples of a day';
CREATE INDEX spo2_samples_observation ON wellbeing.spo2_samples (observation_id, subject_key);

CREATE FUNCTION wellbeing.validate_spo2_sample() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog
AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM health.observations o
          JOIN wellbeing.spo2_days d
            ON (d.subject_key, d.day, d.source_key, d.method_version)
             = (NEW.subject_key, NEW.day, NEW.source_key, NEW.method_version)
         WHERE o.id = NEW.observation_id AND o.subject_key = NEW.subject_key
           AND o.evidence_domain = 'wellbeing' AND o.metric = 'oxygen_saturation'
           AND o.start_at = NEW.measured_at AND o.value_num = NEW.value_num
           AND o.device_code = d.device_code AND o.source_code = d.source_code
           AND o.raw_unit IS NOT DISTINCT FROM d.raw_unit
           AND o.is_preferred AND o.quality_status = 'valid'
    ) THEN
        RAISE EXCEPTION 'invalid oxygen saturation evidence' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER validate_spo2_sample BEFORE INSERT OR UPDATE ON wellbeing.spo2_samples
    FOR EACH ROW EXECUTE FUNCTION wellbeing.validate_spo2_sample();

-- ---- 6. Read indexes --------------------------------------------------------------------
-- Series reads filter by subject, source and day (never by method), or by subject and day
-- across sources (primary keys lead with subject_key, day).
DROP INDEX wellbeing.sleep_days_series;
CREATE INDEX sleep_days_source ON wellbeing.sleep_days (subject_key, source_key, day);
DROP INDEX wellbeing.weight_days_series;
CREATE INDEX weight_days_source ON wellbeing.weight_days (subject_key, source_key, day);
DROP INDEX wellbeing.weight_samples_previous;
DROP INDEX wellbeing.heart_rate_days_series;
CREATE INDEX heart_rate_days_source ON wellbeing.heart_rate_days (subject_key, source_key, day);
DROP INDEX wellbeing.bp_series;
DROP INDEX wellbeing.bp_source_time;
DROP INDEX wellbeing.bp_systolic_history;
DROP INDEX wellbeing.bp_diastolic_history;
CREATE INDEX bp_source_day ON wellbeing.bp_measurements (subject_key, source_key, day);
CREATE INDEX bp_source_time ON wellbeing.bp_measurements (subject_key, source_key, measured_at DESC);
CREATE INDEX bp_latest ON wellbeing.bp_measurements (subject_key, measured_at DESC);
CREATE INDEX bp_systolic_history ON wellbeing.bp_measurements (subject_key, source_key, systolic);
CREATE INDEX bp_diastolic_history ON wellbeing.bp_measurements (subject_key, source_key, diastolic);
CREATE INDEX activity_hours_source_day ON wellbeing.activity_hours (subject_key, source_key, day, metric, start_at);
CREATE INDEX activity_hours_day ON wellbeing.activity_hours (subject_key, day, metric, source_key);
CREATE INDEX activity_workouts_day ON wellbeing.activity_workouts (subject_key, day);

-- ---- 7. Manual body measurements ------------------------------------------------------
-- One entry = one source file 'manual/<uuid>' (kind 'manual entry', sha256 and size of the
-- canonical entry JSON, no bytes on disk), one source record (type 'manual entry', payload
-- naming the actor and entry time) and one wellbeing observation (origin 'manual',
-- confirmed canonical unit, day precision). Entries are never edited: a newer entry for
-- the same day and metric supersedes the older one in reads (latest wins).
-- Returns status 'saved' with the observation id, or 'invalid' (nothing written).
CREATE FUNCTION wellbeing.add_body_measurement(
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
    END;
    v_max := CASE v_unit WHEN 'kg' THEN 1000 ELSE 100 END;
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
COMMENT ON FUNCTION wellbeing.add_body_measurement(TEXT, TEXT, DATE, NUMERIC, TEXT)
    IS 'Manual body measurement entry (wellbeing observation, origin manual, provenance names the actor)';

-- ---- 8. Grants ------------------------------------------------------------------------
REVOKE ALL ON FUNCTION wellbeing.add_body_measurement(TEXT, TEXT, DATE, NUMERIC, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION wellbeing.validate_resting_heart_rate(), wellbeing.validate_spo2_sample() FROM PUBLIC;
GRANT USAGE ON SCHEMA wellbeing TO health_web_write;
GRANT EXECUTE ON FUNCTION wellbeing.add_body_measurement(TEXT, TEXT, DATE, NUMERIC, TEXT) TO health_web_write;
GRANT SELECT ON wellbeing.resting_heart_rate_days, wellbeing.spo2_days, wellbeing.spo2_samples
             TO health_agent, health_web_read;
GRANT SELECT, INSERT, UPDATE, DELETE ON wellbeing.resting_heart_rate_days, wellbeing.spo2_days, wellbeing.spo2_samples
             TO health_stats_writer;

COMMENT ON SCHEMA wellbeing IS 'Derived daily wellbeing stats (sleep, weight, BP, heart rate, SpO2) and primary imported activity data';
