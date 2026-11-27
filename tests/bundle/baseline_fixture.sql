-- Small synthetic data set written straight into a fresh baseline database. Seeds the
-- round-trip test (export -> load) when the legacy migrations are not available.
-- Every value is invented. Runs as the superuser in one transaction.

\set ON_ERROR_STOP on
BEGIN;

CREATE FUNCTION pg_temp.h(t TEXT) RETURNS TEXT LANGUAGE sql IMMUTABLE
AS $$ SELECT encode(sha256(convert_to(t, 'UTF8')), 'hex') $$;

INSERT INTO health.subjects (subject_key, display_name, is_default, home_timezone, created_by, updated_by)
VALUES ('second', 'Second subject', false, 'Europe/Berlin', 'test', 'test');

INSERT INTO health.import_runs (id, subject_key, started_at, completed_at, status, summary) OVERRIDING SYSTEM VALUE VALUES
    (3, 'default', '2024-03-01 10:00+00', '2024-03-01 10:01+00', 'completed', '{"files": 2}');

INSERT INTO health.source_files (id, subject_key, path, sha256, bytes, kind, evidence_domain, ingest_source, source_status, import_run_id)
OVERRIDING SYSTEM VALUE VALUES
    (5, 'default', 'clinical/report.md', pg_temp.h('f5'), 100, 'lab_report', 'clinical', 'reviewed_medical', 'reviewed_import', 3),
    (6, 'default', 'wellbeing/part.json', pg_temp.h('f6'), 200, 'huawei:sample_point', 'wellbeing', 'huawei_health_export', 'imported', 3),
    (7, 'second', 'clinical/report.md', pg_temp.h('f7'), 50, 'lab_report', 'clinical', 'reviewed_medical', 'reviewed_import', NULL);

INSERT INTO health.source_records (id, subject_key, source_file_id, record_key, record_hash, type_code, timezone_name,
                                   start_at, end_at, time_precision, payload, record_index) OVERRIDING SYSTEM VALUE VALUES
    (9, 'default', 5, 'row-1', pg_temp.h('r9'), 'lab_row', NULL, NULL, NULL, 'day', '{"test": "Glucose"}', 0),
    (10, 'default', 6, 'sp-1', pg_temp.h('r10'), 'activity', '+0530', '2024-03-02 03:30+00', '2024-03-02 04:30+00', 'minute', '{"steps": 10}', 0);

INSERT INTO health.observations (id, subject_key, semantic_key, metric, value_num, qualifier, unit, raw_unit, unit_status,
                                 origin, quality_status, reference_text, collection_date, timezone_name, start_at,
                                 time_precision, flags, evidence_domain, ingest_source) OVERRIDING SYSTEM VALUE VALUES
    (12, 'default', pg_temp.h('o12'), 'glucose', 5.1, '=', 'mmol/L', 'mmol/L', 'confirmed', 'clinical', 'valid', '3.9-5.8', '2024-03-01', NULL, NULL, 'day', '{}', 'clinical', 'reviewed_medical'),
    (13, 'default', pg_temp.h('o13'), 'crp', 0.3, '<', 'mg/L', 'mg/L', 'confirmed', 'estimated', 'flagged', NULL, '2024-03-01', NULL, NULL, 'day', '["x"]', 'clinical', 'reviewed_medical'),
    (14, 'default', pg_temp.h('o14'), 'steps', 10, '=', 'count', 'count', 'confirmed', 'device', 'valid', NULL, NULL, '+0530', '2024-03-02 03:30+00', 'minute', '{"a": "b, \"c\""}', 'wellbeing', 'huawei_health_export');

INSERT INTO health.observation_sources (observation_id, record_id, subject_key) VALUES
    (12, 9, 'default'), (13, 9, 'default'), (14, 10, 'default');

INSERT INTO health.quality_issues (issue_key, subject_key, source_file_id, record_id, code, detail) VALUES
    (pg_temp.h('q1'), 'default', 5, 9, 'unit_unrecognized', '{"value": "n/a"}');

INSERT INTO health.documents (id, subject_key, source_file_id, kind, content, trust_note) OVERRIDING SYSTEM VALUE VALUES
    (4, 'default', 5, 'lab_report', E'# Synthetic report\nline, "quoted"', 'Synthetic');

INSERT INTO profile.entries (revision, subject_key, kind, birth_date, height_cm, effective_date, recorded_by) OVERRIDING SYSTEM VALUE VALUES
    (2, 'default', 'height', NULL, 170.00, '2023-01-01', 'local:admin'),
    (3, 'default', 'height', NULL, NULL, '2024-01-01', 'local:admin'),
    (4, 'second', 'birth_date', '1990-01-01', NULL, NULL, 'local:admin');

INSERT INTO wellbeing.activity_sources (subject_key, source_key, device_code, source_code, method_version, unit_basis) VALUES
    ('default', repeat('1', 64), 'dev-a', 'src-a', 'activity-v2', 'source');

INSERT INTO wellbeing.activity_days (subject_key, source_key, day, metric, unit, value_num, flags) VALUES
    ('default', repeat('1', 64), '2024-03-02', 'steps', 'count', 10, ARRAY['partial', 'source_merged_steps']);

INSERT INTO wellbeing.activity_day_evidence (subject_key, source_key, day, metric, record_id) VALUES
    ('default', repeat('1', 64), '2024-03-02', 'steps', 10);

INSERT INTO wellbeing.activity_hours (subject_key, source_key, method_version, day, metric, start_at, end_at,
                                      utc_offset_minutes, unit, value_num, record_id, flags) VALUES
    ('default', repeat('1', 64), 'activity-hours-v1', '2024-03-02', 'steps', '2024-03-02 03:30+00', '2024-03-02 04:30+00', 330, 'count', 10, 10, '{}');

INSERT INTO wellbeing.activity_hour_evidence (subject_key, source_key, method_version, day, metric, start_at, record_id) VALUES
    ('default', repeat('1', 64), 'activity-hours-v1', '2024-03-02', 'steps', '2024-03-02 03:30+00', 10);

INSERT INTO wellbeing.activity_workouts (subject_key, source_key, workout_key, day, start_at, end_at, utc_offset_minutes,
                                         activity, raw_values, record_id, flags) VALUES
    ('default', repeat('1', 64), repeat('3', 64), '2024-03-02', '2024-03-02 03:30+00', '2024-03-02 04:00+00', 330,
     'walking', '{"distance_unit": "m"}', 10, ARRAY['source_merged_fields']);

INSERT INTO wellbeing.activity_workout_evidence (subject_key, source_key, workout_key, record_id) VALUES
    ('default', repeat('1', 64), repeat('3', 64), 10);

INSERT INTO wellbeing.workout_heart_rate (subject_key, source_key, workout_key, method_version, record_id, source_lines, samples, excluded_count) VALUES
    ('default', repeat('1', 64), repeat('3', 64), 'workout-hr-v1', 10, '["t=0;hr=100"]', '[[1709350200000, 100]]', 0);

INSERT INTO wellbeing.activity_imports (subject_key, bundle_sha256, method_version, counts) VALUES
    ('default', repeat('5', 64), 'activity-v2', '{"days": 1}');

INSERT INTO access.principals (id, auth_method, identity, role, subject_key, created_by, updated_by) OVERRIDING SYSTEM VALUE VALUES
    (2, 'google', 'reader@example.org', 'reader', 'second', 'local:admin', 'local:admin');
INSERT INTO access.principal_events (id, principal_id, event, role, subject_key, enabled, actor) OVERRIDING SYSTEM VALUE VALUES
    (5, 2, 'created', 'reader', 'second', true, 'local:admin');

INSERT INTO ops.jobs (id, kind, subject_key, params, state, requested_by, reason, requested_at, finished_at) VALUES
    ('eeeeeeee-0000-4000-8000-000000000009', 'refresh_wellbeing', 'default', '{"metric": "all"}', 'succeeded',
     'local:admin', 'rebuild after load', '2024-03-03 08:00+00', '2024-03-03 08:01+00');
INSERT INTO ops.job_events (id, job_id, event, actor, reason) OVERRIDING SYSTEM VALUE VALUES
    (7, 'eeeeeeee-0000-4000-8000-000000000009', 'queued', 'local:admin', 'rebuild after load');

COMMIT;
