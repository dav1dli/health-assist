-- Spot checks after loading the synthetic legacy bundle into a fresh baseline database.
-- Each check raises with its name if it fails. Run with ON_ERROR_STOP.

\set ON_ERROR_STOP on

CREATE FUNCTION pg_temp.check(name TEXT, ok BOOLEAN) RETURNS VOID LANGUAGE plpgsql AS $$
BEGIN
    IF ok IS NOT TRUE THEN
        RAISE EXCEPTION 'check failed: %', name;
    END IF;
END $$;

-- Subject: everything belongs to the seeded default subject.
SELECT pg_temp.check('subjects unchanged', (SELECT array_agg(subject_key) FROM health.subjects) = ARRAY['default']);
SELECT pg_temp.check('source_files subject', (SELECT bool_and(subject_key = 'default') AND count(*) = 5 FROM health.source_files));
SELECT pg_temp.check('observations subject', (SELECT bool_and(subject_key = 'default') FROM health.observations));
SELECT pg_temp.check('activity subject', (SELECT bool_and(subject_key = 'default') FROM wellbeing.activity_hours));
SELECT pg_temp.check('import_run_id is NULL', (SELECT bool_and(import_run_id IS NULL) FROM health.source_files));

-- Evidence copied verbatim: raw offsets, qualifiers, origins, flags JSONB, epoch ms.
SELECT pg_temp.check('raw +HHMM offset kept', (SELECT timezone_name FROM health.observations WHERE id = 34) = '+0530');
SELECT pg_temp.check('raw -HHMM offset kept', (SELECT timezone_name FROM health.source_records WHERE id = 24) = '-0330');
SELECT pg_temp.check('qualifier kept', (SELECT qualifier FROM health.observations WHERE id = 32) = '<');
SELECT pg_temp.check('estimated origin kept', (SELECT origin || '/' || qualifier || '/' || is_preferred FROM health.observations WHERE id = 33) = 'estimated/>=/false');
SELECT pg_temp.check('patient report kept', (SELECT value_text FROM health.observations WHERE id = 36 AND origin = 'patient_reported') = 'mild headache in the evening');
SELECT pg_temp.check('observation flags JSONB kept', (SELECT flags FROM health.observations WHERE id = 34) = '{"raw_flag": 1}'::jsonb);
SELECT pg_temp.check('raw unit kept', (SELECT raw_unit FROM health.observations WHERE id = 34) = 'count/min');
SELECT pg_temp.check('epoch ms kept', (SELECT start_epoch_ms FROM health.source_records WHERE id = 23) = 1704857400000);
SELECT pg_temp.check('estimated not pooled', NOT EXISTS (SELECT 1 FROM health.exact_observations WHERE id = 33));
SELECT pg_temp.check('document text kept', (SELECT content FROM health.documents WHERE id = 42) = E'Synthetic upload A, "quoted", comma, and a\\nnewline');
SELECT pg_temp.check('bytea kept', (SELECT original FROM intake.documents WHERE filename = 'upload-b.md') = '\x00ff10'::bytea);

-- Scalar quality-issue details are wrapped.
SELECT pg_temp.check('scalar detail wrapped (string)', (SELECT detail FROM health.quality_issues WHERE code = 'value_unparseable') = '{"value": "n/a"}'::jsonb);
SELECT pg_temp.check('scalar detail wrapped (number)', (SELECT detail FROM health.quality_issues WHERE code = 'duplicate_point') = '{"value": 42}'::jsonb);
SELECT pg_temp.check('object detail unchanged', (SELECT detail FROM health.quality_issues WHERE code = 'unit_unrecognized') = '{"unit": "mmol/l?"}'::jsonb);

-- Activity: unit_basis, method_version, units, flags, offsets.
SELECT pg_temp.check('unit_basis source', (SELECT unit_basis || '/' || method_version FROM wellbeing.activity_sources WHERE source_key = repeat('1', 64)) = 'source/activity-v2');
SELECT pg_temp.check('unit_basis default', (SELECT unit_basis FROM wellbeing.activity_sources WHERE source_key = repeat('2', 64)) = 'default');
SELECT pg_temp.check('day units', (SELECT string_agg(metric || '=' || unit, ',' ORDER BY metric) FROM wellbeing.activity_days WHERE source_key = repeat('1', 64)) = 'exercise=min,move=kcal,steps=count');
SELECT pg_temp.check('day flags + partial', (SELECT flags FROM wellbeing.activity_days WHERE metric = 'steps' AND source_key = repeat('1', 64)) = ARRAY['source_merged_steps', 'partial']);
SELECT pg_temp.check('day flags keep order', (SELECT flags FROM wellbeing.activity_days WHERE metric = 'exercise') = ARRAY['conflicting_snapshots', 'missing_or_invalid_source_value', 'partial']);
SELECT pg_temp.check('partial not duplicated', (SELECT flags FROM wellbeing.activity_days WHERE source_key = repeat('2', 64)) = ARRAY['partial']);
SELECT pg_temp.check('day without partial', (SELECT flags FROM wellbeing.activity_days WHERE metric = 'move') = ARRAY['source_merged_calorie']);
SELECT pg_temp.check('unavailable day kept', (SELECT value_num IS NULL AND unavailable_reason = 'conflicting snapshots' FROM wellbeing.activity_days WHERE metric = 'exercise'));
SELECT pg_temp.check('hour offset +330', (SELECT utc_offset_minutes || '/' || offset_assumed || '/' || method_version || '/' || unit FROM wellbeing.activity_hours WHERE metric = 'steps') = '330/false/activity-hours-v1/count');
SELECT pg_temp.check('hour offset -300 + flags', (SELECT utc_offset_minutes || '/' || array_to_string(flags, ',') || '/' || method_version FROM wellbeing.activity_hours WHERE metric = 'move') = '-300/source_merged_fields,partial/activity-v1');
SELECT pg_temp.check('hour evidence method', (SELECT string_agg(method_version, ',' ORDER BY metric) FROM wellbeing.activity_hour_evidence) = 'activity-v1,activity-hours-v1');
SELECT pg_temp.check('workout flags/offset', (SELECT utc_offset_minutes || '/' || array_to_string(flags, ',') FROM wellbeing.activity_workouts WHERE workout_key = repeat('3', 64)) = '330/source_merged_fields');
SELECT pg_temp.check('workout empty flags', (SELECT flags = '{}' AND utc_offset_minutes = -60 FROM wellbeing.activity_workouts WHERE workout_key = repeat('4', 64)));
SELECT pg_temp.check('workout raw values', (SELECT raw_values ->> 'calorie_unit' FROM wellbeing.activity_workouts WHERE workout_key = repeat('3', 64)) = 'cal');
SELECT pg_temp.check('workout heart rate', (SELECT jsonb_array_length(samples) = 2 AND excluded_count = 1 AND method_version = 'workout-hr-v1' FROM wellbeing.workout_heart_rate));
SELECT pg_temp.check('import fingerprints subject', (SELECT count(*) FROM wellbeing.activity_imports WHERE subject_key = 'default') = 1);

-- Derived wellbeing tables are rebuilt later, never carried.
SELECT pg_temp.check('derived tables empty',
    NOT EXISTS (SELECT 1 FROM wellbeing.sleep_days) AND NOT EXISTS (SELECT 1 FROM wellbeing.weight_days)
    AND NOT EXISTS (SELECT 1 FROM wellbeing.bp_measurements) AND NOT EXISTS (SELECT 1 FROM wellbeing.heart_rate_days));
SELECT pg_temp.check('access empty', NOT EXISTS (SELECT 1 FROM access.principals));

-- Profile: revisions and cleared values kept.
SELECT pg_temp.check('cleared height kept', (SELECT height_cm IS NULL AND effective_date = '2024-01-01' FROM profile.entries WHERE revision = 103));
SELECT pg_temp.check('cleared muscle mass kept', (SELECT mass_kg IS NULL FROM profile.muscle_mass_entries WHERE revision = 112));
SELECT pg_temp.check('profile revisions', (SELECT array_agg(revision ORDER BY revision) FROM profile.entries) = ARRAY[101, 102, 103, 104]::bigint[]);

-- Intake, filing, deletion, assay.
SELECT pg_temp.check('deletion receipt', (SELECT filed_document_id = 43 AND subject_key = 'default' FROM health.document_deletions));
SELECT pg_temp.check('active applications', (SELECT array_agg(result_id) FROM assay.active_applications) = ARRAY[91]::bigint[]);
SELECT pg_temp.check('decision ids kept', (SELECT array_agg(id ORDER BY id) FROM intake.decisions) = ARRAY[51, 52, 53]::bigint[]);

-- Jobs: kinds renamed, system-wide, empty params.
SELECT pg_temp.check('job kinds renamed', (SELECT string_agg(kind, ',' ORDER BY requested_at) FROM ops.jobs) = 'database_check,validate_clinical,import_clinical');
SELECT pg_temp.check('jobs system-wide', (SELECT bool_and(subject_key IS NULL AND params = '{}'::jsonb) FROM ops.jobs));

-- Identity sequences continue after the loaded ids.
SELECT pg_temp.check('source_files sequence', nextval(pg_get_serial_sequence('health.source_files', 'id')) = 16);
SELECT pg_temp.check('observations sequence', nextval(pg_get_serial_sequence('health.observations', 'id')) = 37);
SELECT pg_temp.check('job_events sequence', nextval(pg_get_serial_sequence('ops.job_events', 'id')) = 209);
SELECT pg_temp.check('profile sequence', nextval(pg_get_serial_sequence('profile.entries', 'revision')) = 105);
SELECT pg_temp.check('empty table sequence', nextval(pg_get_serial_sequence('access.principals', 'id')) = 1);

SELECT 'load checks passed' AS result;
