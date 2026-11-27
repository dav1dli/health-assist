-- Synthetic legacy data (schema after legacy migrations 001-034) for the bundle test.
-- Every value is invented. Covers each carried table and the tricky mappings: qualifiers,
-- estimated / patient-reported origins, raw ±HHMM offsets, activity flags and partial,
-- unit_basis, hourly offsets, cleared profile values, intake flow, assay mapping,
-- deletion receipt, scalar quality-issue detail and renamed job kinds.
-- Runs as the superuser (it uses a pg_temp helper) in one transaction.

\set ON_ERROR_STOP on
BEGIN;

CREATE FUNCTION pg_temp.h(t TEXT) RETURNS TEXT LANGUAGE sql IMMUTABLE
AS $$ SELECT encode(sha256(convert_to(t, 'UTF8')), 'hex') $$;

-- ---- health: import runs, files, records --------------------------------------------
INSERT INTO health.import_runs (id, started_at, completed_at, status, summary) OVERRIDING SYSTEM VALUE VALUES
    (7, '2024-01-02 10:00+00', '2024-01-02 10:05+00', 'completed', '{"files": 2, "observations": 6}'),
    (8, '2024-02-01 09:00+00', NULL, 'failed', '{}');

INSERT INTO health.source_files (id, path, sha256, bytes, kind, imported_at, evidence_domain, ingest_source,
                                 source_status, duplicate_of, source_error, record_count) OVERRIDING SYSTEM VALUE VALUES
    (11, 'clinical/lab-2024-01.md', pg_temp.h('f11'), 1200, 'lab_report', '2024-01-02 10:01+00', 'clinical', 'reviewed_medical', 'reviewed_import', NULL, NULL, 2),
    (12, 'wellbeing/export-part-1.json', pg_temp.h('f12'), 4096, 'huawei:sample_point', '2024-01-03 08:00+00', 'wellbeing', 'huawei_health_export', 'imported', NULL, NULL, 4),
    (13, 'intake/upload-a.md', pg_temp.h('f13'), 300, 'intake_markdown', '2024-01-04 08:00+00', 'clinical', 'reviewed_medical', 'reviewed_import', NULL, NULL, 0),
    (14, 'intake/upload-b.md', pg_temp.h('f14'), 310, 'intake_markdown', '2024-01-05 08:00+00', 'clinical', 'reviewed_medical', 'reviewed_import', NULL, NULL, 0),
    (15, 'clinical/dup-lab.md', pg_temp.h('f11'), 1200, 'lab_report', '2024-01-06 08:00+00', 'clinical', 'reviewed_medical', 'duplicate', 'clinical/lab-2024-01.md', 'same bytes as an earlier file', 0);

INSERT INTO health.source_records (id, source_file_id, record_key, record_hash, subject_key, type_code, device_code,
                                   source_code, source_version, collection_date, collection_local, timezone_name,
                                   start_at, end_at, time_precision, payload, record_index, native_id,
                                   record_version, start_epoch_ms, end_epoch_ms) OVERRIDING SYSTEM VALUE VALUES
    (21, 11, 'row-1', pg_temp.h('r21'), 'local', 'lab_row', NULL, NULL, NULL, '2024-01-02', NULL, NULL, NULL, NULL, 'day', '{"test": "Glucose", "value": "5.4"}', 0, NULL, NULL, NULL, NULL),
    (22, 11, 'row-2', pg_temp.h('r22'), 'local', 'lab_row', NULL, NULL, NULL, '2024-01-02', NULL, NULL, NULL, NULL, 'day', '["CRP", "<0.5"]', 1, NULL, NULL, NULL, NULL),
    (23, 12, 'sp-1', pg_temp.h('r23'), 'local', 'heart_rate', 'dev-a', 'src-a', '1.0', NULL, '2024-01-10 09:00', '+0530', '2024-01-10 03:30+00', '2024-01-10 03:30+00', 'millisecond', '{"v": 61}', 0, 'n-1', 3, 1704857400000, 1704857400000),
    (24, 12, 'sp-2', pg_temp.h('r24'), 'local', 'weight', 'dev-a', 'src-a', '1.0', NULL, '2024-01-10 06:00', '-0330', '2024-01-10 09:30+00', NULL, 'second', '{"v": 72.5}', 1, 'n-2', 1, 1704879000000, NULL),
    (25, 12, 'sp-3', pg_temp.h('r25'), 'local', 'activity', 'dev-a', 'src-a', '1.0', NULL, NULL, '+0000', '2024-01-10 03:30+00', '2024-01-10 04:30+00', 'minute', '{"steps": 500}', 2, NULL, NULL, NULL, NULL),
    (26, 12, 'sp-4', pg_temp.h('r26'), 'local', 'workout', 'dev-a', 'src-a', '1.0', NULL, NULL, NULL, '2024-01-10 01:00+00', '2024-01-10 01:45+00', 'unknown', '{"hr": [120, 130]}', 3, NULL, NULL, NULL, NULL);

-- ---- observations: qualifiers, origins, raw offsets ----------------------------------
INSERT INTO health.observations (id, semantic_key, subject_key, metric, value_num, value_text, qualifier, unit,
                                 unit_status, origin, quality_status, reference_text, collection_date,
                                 collection_local, timezone_name, start_at, end_at, time_precision, is_preferred,
                                 device_code, source_code, flags, evidence_domain, ingest_source, series_key,
                                 version, raw_unit, start_epoch_ms, end_epoch_ms) OVERRIDING SYSTEM VALUE VALUES
    (31, pg_temp.h('o31'), 'local', 'glucose', 5.4, NULL, '=', 'mmol/L', 'confirmed', 'clinical', 'valid', '3.9-5.8', '2024-01-02', NULL, NULL, NULL, NULL, 'day', true, NULL, NULL, '{}', 'clinical', 'reviewed_medical', NULL, NULL, 'mmol/L', NULL, NULL),
    (32, pg_temp.h('o32'), 'local', 'crp', 0.5, NULL, '<', 'mg/L', 'confirmed', 'clinical', 'valid', '<5', '2024-01-02', NULL, NULL, NULL, NULL, 'day', true, NULL, NULL, '{}', 'clinical', 'reviewed_medical', NULL, NULL, 'mg/L', NULL, NULL),
    (33, pg_temp.h('o33'), 'local', 'egfr', 88, NULL, '>=', 'mL/min/1.73m2', 'unverified', 'estimated', 'flagged', NULL, '2024-01-02', NULL, NULL, NULL, NULL, 'day', false, NULL, NULL, '["calculated"]', 'clinical', 'reviewed_medical', NULL, NULL, 'ml/min', NULL, NULL),
    (34, pg_temp.h('o34'), 'local', 'heart_rate.dynamic', 61, NULL, '=', 'bpm', 'confirmed', 'device', 'valid', NULL, NULL, '2024-01-10 09:00', '+0530', '2024-01-10 03:30+00', '2024-01-10 03:30+00', 'millisecond', true, 'dev-a', 'src-a', '{"raw_flag": 1}', 'wellbeing', 'huawei_health_export', 'hr-series', 3, 'count/min', 1704857400000, 1704857400000),
    (35, pg_temp.h('o35'), 'local', 'body_weight', 72.5, NULL, '=', 'kg', 'confirmed', 'device', 'valid', NULL, NULL, '2024-01-10 06:00', '-0330', '2024-01-10 09:30+00', NULL, 'second', true, 'dev-a', 'src-a', '{}', 'wellbeing', 'huawei_health_export', 'weight-series', 1, 'kg', 1704879000000, NULL),
    (36, pg_temp.h('o36'), 'local', 'symptom.note', NULL, 'mild headache in the evening', '=', NULL, 'unverified', 'patient_reported', 'unverified', NULL, '2024-01-03', NULL, NULL, NULL, NULL, 'day', true, NULL, NULL, '{}', 'clinical', 'reviewed_medical', NULL, NULL, NULL, NULL, NULL);

INSERT INTO health.observation_sources (observation_id, record_id) VALUES
    (31, 21), (32, 22), (33, 21), (33, 22), (34, 23), (35, 24);

-- Scalar details must be wrapped as {"value": ...} by the exporter.
INSERT INTO health.quality_issues (issue_key, source_file_id, record_id, code, detail, evidence_domain, ingest_source) VALUES
    (pg_temp.h('q1'), 11, NULL, 'unit_unrecognized', '{"unit": "mmol/l?"}', 'clinical', 'reviewed_medical'),
    (pg_temp.h('q2'), 12, 24, 'value_unparseable', '"n/a"', 'wellbeing', 'huawei_health_export'),
    (pg_temp.h('q3'), NULL, 23, 'duplicate_point', '42', 'wellbeing', 'huawei_health_export');

INSERT INTO health.documents (id, source_file_id, subject_key, kind, content, trust_note, updated_at) OVERRIDING SYSTEM VALUE VALUES
    (41, 11, 'local', 'lab_report', '# Synthetic lab report\nGlucose 5.4 mmol/L', 'Transcribed from a synthetic file', '2024-01-02 10:02+00'),
    (42, 13, 'local', 'intake_markdown', 'Synthetic upload A, "quoted", comma, and a\nnewline', 'Reviewed intake', '2024-01-04 08:01+00'),
    (43, 14, 'local', 'intake_markdown', 'Synthetic upload B', 'Reviewed intake', '2024-01-05 08:01+00');

-- ---- intake: upload -> proposals -> decisions -> cards -> intents -------------------
INSERT INTO intake.documents (id, sha256, filename, media_type, original, pages, extraction_method, received_at) VALUES
    ('aaaaaaaa-0000-4000-8000-000000000001', pg_temp.h('f13'), 'upload-a.md', 'text/markdown', convert_to('# Upload A', 'UTF8'), '["page one"]', 'markdown', '2024-01-04 07:00+00'),
    ('aaaaaaaa-0000-4000-8000-000000000002', pg_temp.h('f14'), 'upload-b.md', 'text/markdown', '\x00ff10'::bytea, '["page one", "page two"]', 'markdown', '2024-01-05 07:00+00');

INSERT INTO intake.proposals (document_id, revision, sha256, payload, created_at) VALUES
    ('aaaaaaaa-0000-4000-8000-000000000001', 1, pg_temp.h('p1'), '{"kind": "lab", "rows": 1}', '2024-01-04 07:10+00'),
    ('aaaaaaaa-0000-4000-8000-000000000001', 2, pg_temp.h('p2'), '{"kind": "lab", "rows": 2}', '2024-01-04 07:20+00'),
    ('aaaaaaaa-0000-4000-8000-000000000002', 1, pg_temp.h('p3'), '{"kind": "lab", "rows": 1}', '2024-01-05 07:10+00');

INSERT INTO intake.decisions (id, document_id, revision, proposal_sha256, decision, reviewer, reason, decided_at,
                              clarifications_acknowledged) OVERRIDING SYSTEM VALUE VALUES
    (51, 'aaaaaaaa-0000-4000-8000-000000000001', 1, pg_temp.h('p1'), 'correct', 'telegram:100200300', 'second row missing', '2024-01-04 07:15+00', false),
    (52, 'aaaaaaaa-0000-4000-8000-000000000001', 2, pg_temp.h('p2'), 'accept', 'telegram:100200300', 'looks right', '2024-01-04 07:25+00', true),
    (53, 'aaaaaaaa-0000-4000-8000-000000000002', 1, pg_temp.h('p3'), 'accept', 'local:reviewer', 'ok', '2024-01-05 07:15+00', false);

INSERT INTO intake.review_cards (id, document_id, revision, source_sha256, proposal_sha256, telegram_user_id, created_at, expires_at) VALUES
    ('bbbbbbbb-0000-4000-8000-000000000001', 'aaaaaaaa-0000-4000-8000-000000000001', 2, pg_temp.h('f13'), pg_temp.h('p2'), '100200300', '2024-01-04 07:21+00', '2024-01-04 07:51+00'),
    ('bbbbbbbb-0000-4000-8000-000000000002', 'aaaaaaaa-0000-4000-8000-000000000002', 1, pg_temp.h('f14'), pg_temp.h('p3'), '100200300', '2024-01-05 07:11+00', '2024-01-05 07:41+00');

INSERT INTO intake.review_intents (id, card_id, choice, telegram_user_id, created_at) OVERRIDING SYSTEM VALUE VALUES
    (61, 'bbbbbbbb-0000-4000-8000-000000000001', 'accept', '100200300', '2024-01-04 07:24+00');

-- ---- filed intake results ----------------------------------------------------------
INSERT INTO health.accepted_intakes (document_id, revision, proposal_sha256, source_file_id, decision_id, payload) VALUES
    ('aaaaaaaa-0000-4000-8000-000000000001', 2, pg_temp.h('p2'), 13, 52, '{"kind": "lab", "rows": 2}'),
    ('aaaaaaaa-0000-4000-8000-000000000002', 1, pg_temp.h('p3'), 14, 53, '{"kind": "lab", "rows": 1}');

INSERT INTO health.medication_orders (id, document_id, drug_name, strength, formulation, dose, route, schedule_text,
                                      start_date, end_date, indication_text, indication_source, evidence) OVERRIDING SYSTEM VALUE VALUES
    (71, 'aaaaaaaa-0000-4000-8000-000000000001', 'Examplomycin', '10 mg', 'tablet', '1', 'oral', 'once daily', '2024-01-04', '2024-01-14', NULL, 'not_documented', '{"page": 1}');

INSERT INTO health.pharmacy_sales (document_id, sale_date, pharmacy_name, currency, total_price, evidence, currency_source) VALUES
    ('aaaaaaaa-0000-4000-8000-000000000001', '2024-01-04', 'Synthetic Pharmacy', 'EUR', 12.50, '{"page": 1}', 'default_eur');

INSERT INTO health.pharmacy_items (id, document_id, product_name, quantity, unit_price, line_total, evidence) OVERRIDING SYSTEM VALUE VALUES
    (81, 'aaaaaaaa-0000-4000-8000-000000000001', 'Examplomycin 10 mg', 1, 12.50, 12.50, '{"line": 1}');

INSERT INTO health.intake_laboratory_results (id, document_id, test_name, collection_date, result_text, unit, reference_text,
                                              evidence, specimen, method, laboratory, accession) OVERRIDING SYSTEM VALUE VALUES
    (91, 'aaaaaaaa-0000-4000-8000-000000000001', 'Glucose', '2024-01-02', '5.4', 'mmol/L', '3.9-5.8', '{"row": 1}', 'serum', NULL, 'Synthetic Lab', 'ACC-1'),
    (92, 'aaaaaaaa-0000-4000-8000-000000000001', 'CRP', '2024-01-02', '<0.5', 'mg/L', '<5', '{"row": 2}', NULL, NULL, NULL, NULL),
    (93, 'aaaaaaaa-0000-4000-8000-000000000002', 'Glucose', '2024-01-05', '5.1', 'mmol/L', NULL, '{"row": 1}', NULL, NULL, NULL, NULL);

INSERT INTO health.document_deletions (document_id, filed_document_id, source_file_id, source_sha256, deleted_by, reason, deleted_at) VALUES
    ('aaaaaaaa-0000-4000-8000-000000000002', 43, 14, pg_temp.h('f14'), 'local:admin', 'synthetic duplicate upload', '2024-01-06 09:00+00');

-- ---- assay: mapping, decision, application, revocations -----------------------------
INSERT INTO assay.mapping_versions (mapping_id, version, proposal_sha256, payload, evidence_result_id, proposed_by, proposed_at) VALUES
    ('cccccccc-0000-4000-8000-000000000001', 1, pg_temp.h('m1v1'), '{"canonical_metric": "glucose", "context": {"unit": "mmol/L"}}', 91, 'agent', '2024-01-07 10:00+00'),
    ('cccccccc-0000-4000-8000-000000000002', 1, pg_temp.h('m2v1'), '{"canonical_metric": "crp"}', 92, 'agent', '2024-01-07 10:05+00');

INSERT INTO assay.mapping_decisions (mapping_id, version, proposal_sha256, decision, reviewer, reason, decided_at) VALUES
    ('cccccccc-0000-4000-8000-000000000001', 1, pg_temp.h('m1v1'), 'approve', 'local:reviewer', 'matches the lab', '2024-01-07 11:00+00'),
    ('cccccccc-0000-4000-8000-000000000002', 1, pg_temp.h('m2v1'), 'approve', 'local:reviewer', 'matches the lab', '2024-01-07 11:05+00');

INSERT INTO assay.mapping_revocations (mapping_id, version, reviewer, reason, revoked_at) VALUES
    ('cccccccc-0000-4000-8000-000000000002', 1, 'local:reviewer', 'wrong specimen', '2024-01-08 09:00+00');

INSERT INTO assay.result_applications (id, result_id, mapping_id, version, proposal_sha256, result_sha256, reviewer, reason, applied_at) VALUES
    ('dddddddd-0000-4000-8000-000000000001', 91, 'cccccccc-0000-4000-8000-000000000001', 1, pg_temp.h('m1v1'), pg_temp.h('lr91'), 'local:reviewer', 'apply mapping', '2024-01-07 12:00+00'),
    ('dddddddd-0000-4000-8000-000000000002', 93, 'cccccccc-0000-4000-8000-000000000001', 1, pg_temp.h('m1v1'), pg_temp.h('lr93'), 'local:reviewer', 'apply mapping', '2024-01-07 12:05+00');

INSERT INTO assay.application_revocations (application_id, reviewer, reason, revoked_at) VALUES
    ('dddddddd-0000-4000-8000-000000000002', 'local:reviewer', 'document deleted', '2024-01-08 10:00+00');

-- ---- wellbeing_profile: revisions, including cleared (NULL) values -------------------
INSERT INTO wellbeing_profile.entries (revision, subject_key, kind, birth_date, height_cm, effective_date, recorded_at, recorded_by) OVERRIDING SYSTEM VALUE VALUES
    (101, 'local', 'birth_date', '1980-05-06', NULL, NULL, '2024-01-01 10:00+00', 'local:admin'),
    (102, 'local', 'height', NULL, 180.50, '2023-01-01', '2024-01-01 10:01+00', 'local:admin'),
    (103, 'local', 'height', NULL, NULL, '2024-01-01', '2024-01-01 10:02+00', 'local:admin'),
    (104, 'local', 'birth_date', NULL, NULL, NULL, '2024-01-01 10:03+00', 'local:admin');

INSERT INTO wellbeing_profile.muscle_mass_entries (revision, subject_key, measured_day, mass_kg, recorded_at, recorded_by) OVERRIDING SYSTEM VALUE VALUES
    (111, 'local', '2024-01-05', 35.20, '2024-01-05 10:00+00', 'local:admin'),
    (112, 'local', '2024-01-05', NULL, '2024-01-05 10:01+00', 'local:admin');

INSERT INTO wellbeing_profile.activity_goal_entries (revision, subject_key, move_kcal, steps, recorded_at, recorded_by) OVERRIDING SYSTEM VALUE VALUES
    (121, 'local', 600, 10000, '2024-01-01 11:00+00', 'local:admin'),
    (122, 'local', 500, 8000, '2024-01-02 11:00+00', 'local:admin');

-- ---- wellbeing_stats activity (primary) --------------------------------------------
INSERT INTO wellbeing_stats.activity_sources (subject_key, source_key, device_code, source_code, mapping_version, unit_basis) VALUES
    ('local', repeat('1', 64), 'dev-a', 'src-a', 'activity-v2', 'source-confirmed'),
    ('local', repeat('2', 64), 'dev-b', 'src-b', 'activity-v1', 'operator-approved');

INSERT INTO wellbeing_stats.activity_days (subject_key, source_key, activity_day, metric, value, partial, unavailable_reason, quality_flags, refreshed_at) VALUES
    ('local', repeat('1', 64), '2024-01-10', 'move', 450.5, false, NULL, '["source_merged_calorie"]', '2024-01-11 00:00+00'),
    ('local', repeat('1', 64), '2024-01-10', 'steps', 8000, true, NULL, '["source_merged_steps"]', '2024-01-11 00:00+00'),
    ('local', repeat('1', 64), '2024-01-10', 'exercise', NULL, true, 'conflicting snapshots', '["conflicting_snapshots", "missing_or_invalid_source_value"]', '2024-01-11 00:00+00'),
    ('local', repeat('2', 64), '2024-01-11', 'steps', 1234, true, NULL, '["partial"]', '2024-01-12 00:00+00');

INSERT INTO wellbeing_stats.activity_day_evidence (subject_key, source_key, activity_day, metric, record_id) VALUES
    ('local', repeat('1', 64), '2024-01-10', 'move', 25),
    ('local', repeat('1', 64), '2024-01-10', 'steps', 25),
    ('local', repeat('1', 64), '2024-01-10', 'steps', 26);

-- +05:30 and -05:00 device offsets, in minutes.
INSERT INTO wellbeing_stats.activity_hours (subject_key, source_key, activity_day, metric, start_at, end_at, utc_offset_minutes,
                                            value, partial, record_id, method_version, quality_flags) VALUES
    ('local', repeat('1', 64), '2024-01-10', 'steps', '2024-01-10 03:30+00', '2024-01-10 04:30+00', 330, 500, false, 25, 'activity-hours-v1', '[]'),
    ('local', repeat('1', 64), '2024-01-10', 'move', '2024-01-10 13:00+00', '2024-01-10 14:00+00', -300, 30.5, true, 26, 'activity-v1', '["source_merged_fields"]');

INSERT INTO wellbeing_stats.activity_hour_evidence (subject_key, source_key, activity_day, metric, start_at, record_id) VALUES
    ('local', repeat('1', 64), '2024-01-10', 'steps', '2024-01-10 03:30+00', 25),
    ('local', repeat('1', 64), '2024-01-10', 'move', '2024-01-10 13:00+00', 26);

INSERT INTO wellbeing_stats.activity_workouts (subject_key, source_key, workout_key, activity_day, start_at, end_at, utc_offset_minutes,
                                               activity, duration_ms, calories_kcal, steps, distance_m, average_pulse, raw_values,
                                               quality_flags, record_id) VALUES
    ('local', repeat('1', 64), repeat('3', 64), '2024-01-10', '2024-01-10 01:00+00', '2024-01-10 01:45+00', 330, 'running',
     2700000, 300, 4000, 5000.5, 140, '{"calorie": 300000, "calorie_unit": "cal"}', '["source_merged_fields"]', 26),
    ('local', repeat('2', 64), repeat('4', 64), '2024-01-11', '2024-01-11 02:00+00', '2024-01-11 02:30+00', -60, 'walking',
     NULL, NULL, NULL, NULL, NULL, '{}', '[]', 25);

INSERT INTO wellbeing_stats.activity_workout_evidence (subject_key, source_key, workout_key, record_id) VALUES
    ('local', repeat('1', 64), repeat('3', 64), 26),
    ('local', repeat('1', 64), repeat('3', 64), 25),
    ('local', repeat('2', 64), repeat('4', 64), 25);

INSERT INTO wellbeing_stats.workout_heart_rate (subject_key, source_key, workout_key, record_id, method_version, source_lines, samples, excluded_count) VALUES
    ('local', repeat('1', 64), repeat('3', 64), 26, 'workout-hr-v1', '["t=0;hr=120", "t=60;hr=130", "t=120;hr=0"]',
     '[{"t": 0, "bpm": 120}, {"t": 60, "bpm": 130}]', 1);

INSERT INTO wellbeing_stats.activity_imports (bundle_sha256, method_version, imported_at, counts) VALUES
    (repeat('5', 64), 'activity-v2', '2024-01-12 08:00+00', '{"days": 4, "workouts": 2}');
INSERT INTO wellbeing_stats.activity_hour_imports (bundle_sha256, method_version, imported_at, counts) VALUES
    (repeat('6', 64), 'activity-hours-v1', '2024-01-12 08:05+00', '{"hours": 2}');
INSERT INTO wellbeing_stats.workout_heart_rate_imports (bundle_sha256, imported_at, counts) VALUES
    (repeat('7', 64), '2024-01-12 08:10+00', '{"workouts": 1}');

-- ---- ops: jobs with legacy kinds and their events ----------------------------------
INSERT INTO ops.jobs (id, kind, state, requested_by, reason, requested_at, started_at, finished_at, error_code) VALUES
    ('eeeeeeee-0000-4000-8000-000000000001', 'database_check', 'succeeded', 'local:admin', 'routine check', '2024-01-09 08:00+00', '2024-01-09 08:00:01+00', '2024-01-09 08:00:02+00', NULL),
    ('eeeeeeee-0000-4000-8000-000000000002', 'validate_medical', 'failed', 'local:admin', 'revalidate after import', '2024-01-09 09:00+00', '2024-01-09 09:00:01+00', '2024-01-09 09:00:05+00', 'operation_failed'),
    ('eeeeeeee-0000-4000-8000-000000000003', 'import_medical', 'cancelled', 'local:admin', 'import new files', '2024-01-09 10:00+00', NULL, '2024-01-09 10:01+00', NULL);

INSERT INTO ops.job_events (id, job_id, event, actor, reason, created_at) OVERRIDING SYSTEM VALUE VALUES
    (201, 'eeeeeeee-0000-4000-8000-000000000001', 'queued', 'local:admin', 'routine check', '2024-01-09 08:00+00'),
    (202, 'eeeeeeee-0000-4000-8000-000000000001', 'running', 'worker', 'job started', '2024-01-09 08:00:01+00'),
    (203, 'eeeeeeee-0000-4000-8000-000000000001', 'succeeded', 'worker', 'ok', '2024-01-09 08:00:02+00'),
    (204, 'eeeeeeee-0000-4000-8000-000000000002', 'queued', 'local:admin', 'revalidate after import', '2024-01-09 09:00+00'),
    (205, 'eeeeeeee-0000-4000-8000-000000000002', 'running', 'worker', 'job started', '2024-01-09 09:00:01+00'),
    (206, 'eeeeeeee-0000-4000-8000-000000000002', 'failed', 'worker', 'operation failed', '2024-01-09 09:00:05+00'),
    (207, 'eeeeeeee-0000-4000-8000-000000000003', 'queued', 'local:admin', 'import new files', '2024-01-09 10:00+00'),
    (208, 'eeeeeeee-0000-4000-8000-000000000003', 'cancelled', 'local:admin', 'not needed', '2024-01-09 10:01+00');

COMMIT;
