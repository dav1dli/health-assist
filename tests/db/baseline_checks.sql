-- Assertion checks for src/db/schema/001_baseline.sql. Run as the bootstrap superuser
-- after roles.sql and the baseline. Every check raises on failure (psql ON_ERROR_STOP);
-- all data written here is synthetic and rolled back at the end.

\set QUIET on
\o /dev/null
SET client_min_messages = notice;
BEGIN;

-- ---- helpers --------------------------------------------------------------------------

-- Run p_sql as p_role and require that it fails with SQLSTATE p_state.
CREATE FUNCTION pg_temp.expect_error(p_role TEXT, p_sql TEXT, p_state TEXT, p_label TEXT) RETURNS void
    LANGUAGE plpgsql AS $$
DECLARE v_state TEXT;
BEGIN
    EXECUTE format('SET ROLE %I', p_role);
    BEGIN
        EXECUTE p_sql;
    EXCEPTION WHEN others THEN
        v_state := SQLSTATE;
    END;
    RESET ROLE;
    IF v_state IS NULL THEN
        RAISE EXCEPTION 'CHECK FAILED [%]: expected SQLSTATE % but statement succeeded', p_label, p_state;
    ELSIF v_state <> p_state THEN
        RAISE EXCEPTION 'CHECK FAILED [%]: expected SQLSTATE %, got %', p_label, p_state, v_state;
    END IF;
END $$;

-- Run p_sql as p_role and require success.
CREATE FUNCTION pg_temp.expect_ok(p_role TEXT, p_sql TEXT, p_label TEXT) RETURNS void
    LANGUAGE plpgsql AS $$
BEGIN
    EXECUTE format('SET ROLE %I', p_role);
    BEGIN
        EXECUTE p_sql;
    EXCEPTION WHEN others THEN
        RESET ROLE;
        RAISE EXCEPTION 'CHECK FAILED [%]: % (%)', p_label, SQLERRM, SQLSTATE;
    END;
    RESET ROLE;
END $$;

CREATE FUNCTION pg_temp.assert(p_ok BOOLEAN, p_label TEXT) RETURNS void
    LANGUAGE plpgsql AS $$
BEGIN
    IF p_ok IS NOT TRUE THEN
        RAISE EXCEPTION 'CHECK FAILED [%]', p_label;
    END IF;
    RAISE NOTICE 'ok: %', p_label;
END $$;

CREATE TEMP TABLE app_schemas(name) AS
    VALUES ('health'), ('intake'), ('assay'), ('wellbeing'), ('profile'), ('access'), ('ops'), ('device_sync');
GRANT SELECT ON app_schemas TO PUBLIC;

-- =========================================================================================
-- 1. Empty schema: every granted table/view is readable and functions work with no data
-- =========================================================================================
DO $$
DECLARE r RECORD; v_role TEXT; n BIGINT;
BEGIN
    FOREACH v_role IN ARRAY ARRAY['health_migrator', 'health_agent', 'health_web_read', 'health_web_write', 'health_stats_writer', 'health_intake_agent'] LOOP
        FOR r IN SELECT c.oid, n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                  WHERE n.nspname IN (SELECT name FROM app_schemas) AND c.relkind IN ('r', 'v') LOOP
            IF has_table_privilege(v_role, r.oid, 'SELECT') THEN
                EXECUTE format('SET ROLE %I', v_role);
                EXECUTE format('SELECT count(*) FROM %I.%I', r.nspname, r.relname) INTO n;
                RESET ROLE;
            END IF;
        END LOOP;
    END LOOP;
    PERFORM pg_temp.assert(true, 'all granted relations are readable by each login');
END $$;

SELECT pg_temp.assert((SELECT count(*) FROM health.exact_observations) = 0, 'exact_observations empty');
SELECT pg_temp.assert((SELECT count(*) FROM assay.active_applications) = 0, 'active_applications empty');
SELECT pg_temp.assert((SELECT count(*) FROM health.subjects) = 1, 'only the default subject is seeded');
SELECT pg_temp.assert((SELECT count(*) FROM ops.lock_ids) >= 10
                      AND (SELECT count(DISTINCT lock_id) FROM ops.lock_ids) = (SELECT count(*) FROM ops.lock_ids),
                      'lock registry seeded with distinct ids');
SELECT pg_temp.assert((SELECT count(*) FROM health.schema_migrations) = 0, 'schema_migrations exists and is empty');

DO $$
DECLARE v_job ops.jobs;
BEGIN
    SET ROLE health_stats_writer;
    PERFORM pg_try_advisory_lock(ops.lock_id('ops_worker'));
    PERFORM ops.recover_interrupted_jobs('worker:test');
    v_job := ops.start_next_job('worker:test');
    RESET ROLE;
    PERFORM pg_temp.assert(v_job IS NULL OR v_job.id IS NULL, 'worker finds no job on an empty queue');
END $$;

SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT health.delete_filed_document('default', 1, repeat('a', 64), 1, repeat('b', 64), true, 'x.pdf', 'local:admin', 'synthetic reason')$q$,
    '22023', 'deletion on empty schema is callable and refuses');

-- =========================================================================================
-- 2. Subjects: exactly one default
-- =========================================================================================
SELECT pg_temp.assert((SELECT subject_key FROM health.subjects WHERE is_default) = 'default', 'default subject is the seed row');
SELECT pg_temp.assert(EXISTS (
    SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
     WHERE c.relname = 'subjects_one_default' AND i.indisunique AND i.indpred IS NOT NULL),
    'partial unique index on is_default exists');

SELECT pg_temp.expect_error('health_migrator',
    $q$INSERT INTO health.subjects (subject_key, display_name, is_default, created_by, updated_by)
       VALUES ('second', 'Second', true, 'test', 'test')$q$, '23505', 'second default rejected by index');

SET CONSTRAINTS ALL IMMEDIATE;
SELECT pg_temp.expect_error('health_migrator',
    $q$UPDATE health.subjects SET is_default = false$q$, '23514', 'zero defaults rejected');
SET CONSTRAINTS ALL DEFERRED;
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT health.create_subject('bad key', 'Bad', 'UTC', 'local:admin')$q$, '22023', 'invalid subject key rejected');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT health.create_subject('zoneless', 'Zoneless', 'Mars/Olympus', 'local:admin')$q$, '22023', 'invalid timezone rejected');
SELECT pg_temp.expect_ok('health_web_write',
    $q$SELECT health.create_subject('other', 'Other person', 'Europe/Berlin', 'local:admin')$q$, 'create_subject');
SELECT pg_temp.expect_ok('health_web_write',
    $q$SELECT health.update_subject('other', NULL, 'America/New_York', 'local:admin')$q$, 'update_subject');
SELECT pg_temp.expect_ok('health_web_write',
    $q$SELECT health.set_default_subject('other', 'local:admin')$q$, 'set_default_subject');
SELECT pg_temp.assert((SELECT array_agg(subject_key) FROM health.subjects WHERE is_default) = ARRAY['other'],
                      'default switched, still exactly one');
SELECT pg_temp.expect_ok('health_web_write',
    $q$SELECT health.set_default_subject('default', 'local:admin')$q$, 'set_default_subject back');
SELECT pg_temp.assert((SELECT home_timezone FROM health.subjects WHERE subject_key = 'other') = 'America/New_York',
                      'home timezone updated');

-- =========================================================================================
-- 3. Synthetic evidence for two subjects; cross-subject links rejected
-- =========================================================================================
INSERT INTO health.source_files (subject_key, path, sha256, bytes, kind, evidence_domain, ingest_source)
VALUES ('default', 'synthetic/clinical-a.md', repeat('1', 64), 10, 'synthetic', 'clinical', 'reviewed_medical'),
       ('other',   'synthetic/clinical-b.md', repeat('2', 64), 10, 'synthetic', 'clinical', 'reviewed_medical'),
       ('default', 'synthetic/device-a.json', repeat('3', 64), 10, 'synthetic', 'wellbeing', 'huawei_health_export');

INSERT INTO health.source_records (subject_key, source_file_id, record_key, record_hash, type_code, time_precision, payload, start_at)
SELECT f.subject_key, f.id, 'r1', repeat('4', 64), 'synthetic', 'second', '{}'::jsonb, timestamptz '2020-01-02 07:00Z'
  FROM health.source_files f;

INSERT INTO health.observations (subject_key, semantic_key, metric, value_num, unit, unit_status, origin, quality_status,
                                 collection_date, time_precision, evidence_domain, ingest_source, qualifier,
                                 start_at, device_code, source_code, raw_unit)
VALUES ('default', repeat('a', 64), 'synthetic.measured',  1.5, 'mmol/L', 'confirmed', 'clinical',  'valid', '2020-01-01', 'day', 'clinical', 'reviewed_medical', '=', NULL, NULL, NULL, NULL),
       ('default', repeat('b', 64), 'synthetic.estimated', 2.5, 'mmol/L', 'confirmed', 'estimated', 'valid', '2020-01-01', 'day', 'clinical', 'reviewed_medical', '=', NULL, NULL, NULL, NULL),
       ('default', repeat('c', 64), 'synthetic.censored',  0.1, 'mmol/L', 'confirmed', 'clinical',  'valid', '2020-01-01', 'day', 'clinical', 'reviewed_medical', '<', NULL, NULL, NULL, NULL),
       ('default', repeat('d', 64), 'body_weight',         70,  'kg',     'confirmed', 'device',    'valid', '2020-01-02', 'second', 'wellbeing', 'huawei_health_export', '=', timestamptz '2020-01-02 07:00Z', 'dev', 'src', 'kg'),
       ('default', repeat('e', 64), 'synthetic.reported',  3.5, 'mmol/L', 'confirmed', 'patient_reported', 'valid', '2020-01-01', 'day', 'clinical', 'reviewed_medical', '=', NULL, NULL, NULL, NULL),
       ('other',   repeat('f', 64), 'synthetic.measured',  4.5, 'mmol/L', 'confirmed', 'device',    'valid', '2020-01-01', 'day', 'clinical', 'reviewed_medical', '=', NULL, NULL, NULL, NULL);

SELECT pg_temp.assert(
    (SELECT array_agg(metric || ':' || subject_key ORDER BY metric, subject_key) FROM health.exact_observations)
        = ARRAY['synthetic.measured:default', 'synthetic.measured:other'],
    'exact_observations excludes estimated, patient-reported, wellbeing and qualified rows');
SELECT pg_temp.assert(NOT EXISTS (
    SELECT 1 FROM information_schema.columns
     WHERE table_schema = 'health' AND table_name = 'exact_observations' AND column_name IN ('flags', 'value_text')),
    'exact_observations has an explicit column list');

-- Same-subject link works; cross-subject link fails on either composite FK.
INSERT INTO health.observation_sources (observation_id, record_id, subject_key)
SELECT o.id, r.id, 'default' FROM health.observations o, health.source_records r
 WHERE o.semantic_key = repeat('a', 64) AND r.subject_key = 'default'
   AND r.source_file_id = (SELECT id FROM health.source_files WHERE path = 'synthetic/clinical-a.md');

DO $$
DECLARE v_obs BIGINT; v_rec BIGINT;
BEGIN
    SELECT id INTO v_obs FROM health.observations WHERE semantic_key = repeat('f', 64);   -- subject other
    SELECT r.id INTO v_rec FROM health.source_records r JOIN health.source_files f ON f.id = r.source_file_id
     WHERE f.path = 'synthetic/clinical-a.md';                                              -- subject default
    PERFORM pg_temp.expect_error('health_migrator',
        format('INSERT INTO health.observation_sources VALUES (%s, %s, %L)', v_obs, v_rec, 'default'),
        '23503', 'cross-subject provenance rejected (labelled default)');
    PERFORM pg_temp.expect_error('health_migrator',
        format('INSERT INTO health.observation_sources VALUES (%s, %s, %L)', v_obs, v_rec, 'other'),
        '23503', 'cross-subject provenance rejected (labelled other)');
    PERFORM pg_temp.expect_error('health_migrator',
        format($q$INSERT INTO health.source_records (subject_key, source_file_id, record_key, record_hash, type_code, time_precision, payload)
                  VALUES ('other', (SELECT id FROM health.source_files WHERE path = 'synthetic/clinical-a.md'), 'x', %L, 't', 'day', '{}')$q$,
               repeat('5', 64)),
        '23503', 'record cannot point at another subject''s file');
END $$;

-- =========================================================================================
-- 4. JSONB bounds, enums, flags, unit_basis vocabulary
-- =========================================================================================
SELECT pg_temp.expect_error('health_migrator',
    format($q$INSERT INTO health.source_records (subject_key, source_file_id, record_key, record_hash, type_code, time_precision, payload)
              VALUES ('default', (SELECT id FROM health.source_files WHERE path = 'synthetic/clinical-a.md'), 'big', %L, 't', 'day',
                      jsonb_build_object('blob', repeat('x', 1048577)))$q$, repeat('6', 64)),
    '23514', 'source payload over 1 MiB rejected');
SELECT pg_temp.expect_error('health_migrator',
    $q$INSERT INTO health.import_runs (subject_key, status, summary) VALUES ('default', 'running', '[]')$q$,
    '23514', 'import summary must be an object');
SELECT pg_temp.expect_error('health_migrator',
    $q$INSERT INTO health.import_runs (subject_key, status) VALUES ('default', 'paused')$q$,
    '23514', 'import status enum');

-- weight_days: valid row as stats_writer, then vocabulary checks.
DO $$
DECLARE v_obs BIGINT;
BEGIN
    SELECT id INTO v_obs FROM health.observations WHERE semantic_key = repeat('d', 64);
    PERFORM pg_temp.expect_ok('health_stats_writer', format(
        $q$INSERT INTO wellbeing.weight_days (subject_key, day, source_key, method_version, device_code, source_code,
               ingest_source, raw_unit, unit_basis, value_num, observation_id, sample_count)
           VALUES ('default', '2020-01-02', %L, 'weight-test-v1', 'dev', 'src', 'huawei_health_export', 'kg', 'default', 70, %s, 1)$q$,
        repeat('7', 64), v_obs), 'stats_writer writes weight_days with unit_basis default');
    PERFORM pg_temp.expect_error('health_stats_writer', format(
        $q$INSERT INTO wellbeing.weight_days (subject_key, day, source_key, method_version, device_code, source_code,
               ingest_source, raw_unit, unit_basis, value_num, observation_id, sample_count)
           VALUES ('default', '2020-01-03', %L, 'weight-test-v1', 'dev', 'src', 'huawei_health_export', 'kg', 'operator-range-kg-v1', 70, %s, 1)$q$,
        repeat('7', 64), v_obs), '23514', 'legacy unit_basis value rejected');
    PERFORM pg_temp.expect_error('health_stats_writer', format(
        $q$INSERT INTO wellbeing.weight_days (subject_key, day, source_key, method_version, device_code, source_code,
               ingest_source, raw_unit, unit, unit_basis, value_num, observation_id, sample_count)
           VALUES ('default', '2020-01-04', %L, 'weight-test-v1', 'dev', 'src', 'huawei_health_export', 'lb', 'lb', 'source', 70, %s, 1)$q$,
        repeat('7', 64), v_obs), '23514', 'body weight unit must be kg');
    PERFORM pg_temp.expect_error('health_stats_writer', format(
        $q$INSERT INTO wellbeing.weight_days (subject_key, day, source_key, method_version, device_code, source_code,
               ingest_source, unit_basis, value_num, observation_id, sample_count, flags)
           VALUES ('default', '2020-01-05', %L, 'weight-test-v1', 'dev', 'src', 'huawei_health_export', 'source', 70, %s, 1, '{not_a_flag}')$q$,
        repeat('7', 64), v_obs), '23514', 'flags vocabulary enforced');
    -- A clinical observation cannot back a wellbeing weight row (domain trigger).
    PERFORM pg_temp.expect_error('health_stats_writer', format(
        $q$INSERT INTO wellbeing.weight_days (subject_key, day, source_key, method_version, device_code, source_code,
               ingest_source, unit_basis, value_num, observation_id, sample_count)
           VALUES ('default', '2020-01-06', %L, 'weight-test-v1', 'dev', 'src', 'huawei_health_export', 'source', 70, %s, 1)$q$,
        repeat('7', 64), (SELECT id FROM health.observations WHERE semantic_key = repeat('a', 64))),
        '23514', 'weight trigger rejects clinical evidence');
    -- Another subject's observation is rejected (the BEFORE trigger fires before the composite FK).
    PERFORM pg_temp.expect_error('health_stats_writer', format(
        $q$INSERT INTO wellbeing.weight_days (subject_key, day, source_key, method_version, device_code, source_code,
               ingest_source, unit_basis, value_num, observation_id, sample_count)
           VALUES ('other', '2020-01-02', %L, 'weight-test-v1', 'dev', 'src', 'huawei_health_export', 'source', 70, %s, 1)$q$,
        repeat('7', 64), v_obs), '23514', 'weight row cannot cite another subject''s observation');
END $$;

-- Activity: offset/day consistency and evidence domain.
DO $$
DECLARE v_rec BIGINT; v_clin BIGINT;
BEGIN
    SELECT r.id INTO v_rec FROM health.source_records r JOIN health.source_files f ON f.id = r.source_file_id
     WHERE f.path = 'synthetic/device-a.json';
    SELECT r.id INTO v_clin FROM health.source_records r JOIN health.source_files f ON f.id = r.source_file_id
     WHERE f.path = 'synthetic/clinical-a.md';
    INSERT INTO wellbeing.activity_sources VALUES ('default', repeat('8', 64), 'dev', 'src', 'activity-test-v1', 'default');
    INSERT INTO wellbeing.activity_days (subject_key, source_key, day, metric, unit, value_num, flags)
    VALUES ('default', repeat('8', 64), '2020-01-02', 'steps', 'count', 1234, '{partial}');
    INSERT INTO wellbeing.activity_day_evidence VALUES ('default', repeat('8', 64), '2020-01-02', 'steps', v_rec);
    INSERT INTO wellbeing.activity_hours (subject_key, source_key, method_version, day, metric, start_at, end_at,
                                          utc_offset_minutes, unit, value_num, record_id)
    VALUES ('default', repeat('8', 64), 'hours-test-v1', '2020-01-02', 'steps', '2020-01-02 06:00Z', '2020-01-02 07:00Z',
            60, 'count', 100, v_rec);
    PERFORM pg_temp.expect_error('health_migrator', format(
        $q$INSERT INTO wellbeing.activity_day_evidence VALUES ('default', %L, '2020-01-02', 'steps', %s)$q$,
        repeat('8', 64), v_clin), '23514', 'activity evidence must be wellbeing');
    PERFORM pg_temp.expect_error('health_migrator', format(
        $q$INSERT INTO wellbeing.activity_days (subject_key, source_key, day, metric, unit, value_num)
           VALUES ('default', %L, '2020-01-03', 'move', 'count', 1)$q$, repeat('8', 64)),
        '23514', 'activity unit must match metric');
    PERFORM pg_temp.expect_error('health_migrator', format(
        $q$INSERT INTO wellbeing.activity_hours (subject_key, source_key, method_version, day, metric, start_at, end_at,
               utc_offset_minutes, unit, value_num, record_id)
           VALUES ('default', %L, 'hours-test-v1', '2020-01-03', 'steps', '2020-01-02 06:00Z', '2020-01-02 07:00Z', 60, 'count', 1, %s)$q$,
        repeat('8', 64), v_rec), '23514', 'activity hour local date must equal day');
    -- Cascade: deleting a source removes its days, hours and evidence.
    DELETE FROM wellbeing.activity_sources WHERE source_key = repeat('8', 64);
    PERFORM pg_temp.assert(NOT EXISTS (SELECT 1 FROM wellbeing.activity_day_evidence)
                           AND NOT EXISTS (SELECT 1 FROM wellbeing.activity_hours), 'activity children cascade');
END $$;

-- =========================================================================================
-- 5. Login privileges
-- =========================================================================================
SELECT pg_temp.assert(NOT EXISTS (
    SELECT 1 FROM pg_roles WHERE rolname LIKE 'health\_%' AND (rolsuper OR rolcreaterole OR rolcreatedb OR rolbypassrls)),
    'no health login is privileged');
SELECT pg_temp.assert((SELECT count(*) FROM pg_roles WHERE rolname IN
    ('health_migrator', 'health_agent', 'health_web_read', 'health_web_write', 'health_stats_writer', 'health_intake_agent') AND rolcanlogin) = 6,
    'six logins exist');
SELECT pg_temp.assert(NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname IN
    ('health_importer', 'health_reader', 'health_intake', 'health_reviewer', 'health_reviewer_ui')),
    'legacy logins are not created');
SELECT pg_temp.assert((
    SELECT count(*) FROM pg_db_role_setting s JOIN pg_roles r ON r.oid = s.setrole
     WHERE s.setdatabase = (SELECT oid FROM pg_database WHERE datname = current_database())
       AND r.rolname IN ('health_agent', 'health_web_read')
       AND 'default_transaction_read_only=on' = ANY (s.setconfig)
       AND EXISTS (SELECT 1 FROM unnest(s.setconfig) c WHERE c LIKE 'statement_timeout=%')) = 2,
    'agent and web_read sessions are read-only with a timeout');
SELECT pg_temp.assert((
    SELECT count(*) FROM pg_db_role_setting s JOIN pg_roles r ON r.oid = s.setrole
     WHERE r.rolname IN ('health_migrator', 'health_web_write', 'health_stats_writer')
       AND EXISTS (SELECT 1 FROM unnest(s.setconfig) c WHERE c LIKE 'statement_timeout=%')) = 3,
    'other logins have a timeout');
SELECT pg_temp.assert(NOT has_database_privilege('public', current_database(), 'CONNECT')
                      AND NOT has_schema_privilege('public', 'public', 'USAGE'),
                      'PUBLIC revoked on database and schema public');

-- Ownership: only health_migrator owns schemas, relations and functions.
SELECT pg_temp.assert(NOT EXISTS (
    SELECT 1 FROM pg_namespace WHERE nspname IN (SELECT name FROM app_schemas) AND nspowner <> 'health_migrator'::regrole
    UNION ALL
    SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname IN (SELECT name FROM app_schemas) AND c.relowner <> 'health_migrator'::regrole
    UNION ALL
    SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
     WHERE n.nspname IN (SELECT name FROM app_schemas) AND p.proowner <> 'health_migrator'::regrole),
    'health_migrator owns every object');

-- Functions: no PUBLIC execute; definer functions pin search_path to pg_catalog first.
SELECT pg_temp.assert(NOT EXISTS (
    SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
     WHERE n.nspname IN (SELECT name FROM app_schemas)
       AND (p.proacl IS NULL OR EXISTS (SELECT 1 FROM aclexplode(p.proacl) a WHERE a.grantee = 0))),
    'no function is executable by PUBLIC');
SELECT pg_temp.assert(NOT EXISTS (
    SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
     WHERE n.nspname IN (SELECT name FROM app_schemas) AND p.prosecdef
       AND NOT EXISTS (SELECT 1 FROM unnest(p.proconfig) c WHERE c LIKE 'search_path=pg_catalog,%')),
    'SECURITY DEFINER functions set search_path = pg_catalog, <schema>');

-- No literal subject key in functions or views.
SELECT pg_temp.assert(NOT EXISTS (
    SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
     WHERE n.nspname IN (SELECT name FROM app_schemas) AND (p.prosrc ~ '''default''' OR p.prosrc ~ '''local''')
    UNION ALL
    SELECT 1 FROM pg_views WHERE schemaname IN (SELECT name FROM app_schemas)
       AND (definition ~ '''default''' OR definition ~ '''local''')),
    'no function or view names a subject');

-- Agent: read-only evidence, nothing from intake/ops/access.
SELECT pg_temp.expect_ok('health_agent', 'SELECT count(*) FROM health.observations', 'agent reads observations');
SELECT pg_temp.expect_ok('health_agent', 'SELECT count(*) FROM wellbeing.weight_days', 'agent reads wellbeing');
SELECT pg_temp.expect_ok('health_agent', 'SELECT count(*) FROM profile.entries', 'agent reads profile');
SELECT pg_temp.expect_ok('health_agent', 'SELECT document_id, source_file_id FROM health.document_deletions', 'agent reads deletion ids');
SELECT pg_temp.expect_error('health_agent', 'SELECT reason FROM health.document_deletions', '42501', 'agent cannot read deletion reasons');
SELECT pg_temp.expect_error('health_agent',
    $q$INSERT INTO health.import_runs (subject_key, status) VALUES ('default', 'running')$q$, '42501', 'agent cannot insert');
SELECT pg_temp.expect_error('health_agent', 'DELETE FROM wellbeing.weight_days', '42501', 'agent cannot delete');
SELECT pg_temp.expect_error('health_agent', 'SELECT count(*) FROM intake.documents', '42501', 'agent has no intake');
SELECT pg_temp.expect_error('health_agent', 'SELECT count(*) FROM ops.jobs', '42501', 'agent has no ops');
SELECT pg_temp.expect_error('health_agent', 'SELECT count(*) FROM access.principals', '42501', 'agent has no access');
SELECT pg_temp.expect_error('health_agent',
    $q$SELECT * FROM profile.add_activity_goals('default', 500, 8000, 0, 'agent')$q$, '42501', 'agent cannot call write functions');

-- Web read: reads UI data and principals; no writes, no write functions.
SELECT pg_temp.expect_ok('health_web_read', 'SELECT count(*) FROM access.principals', 'web_read reads principals');
SELECT pg_temp.expect_ok('health_web_read', 'SELECT count(*) FROM intake.proposals', 'web_read reads intake queue');
SELECT pg_temp.expect_ok('health_web_read', 'SELECT count(*) FROM ops.job_events', 'web_read reads job history');
SELECT pg_temp.expect_error('health_web_read',
    $q$INSERT INTO profile.activity_goal_entries (subject_key, move_kcal, steps, recorded_by) VALUES ('default', 1, 1, 'x')$q$,
    '42501', 'web_read cannot insert');
SELECT pg_temp.expect_error('health_web_read', $q$UPDATE ops.jobs SET reason = 'xxxxx'$q$, '42501', 'web_read cannot update');
SELECT pg_temp.expect_error('health_web_read',
    $q$SELECT * FROM profile.add_activity_goals('default', 500, 8000, 0, 'google:reader@example.test')$q$,
    '42501', 'web_read cannot call write functions');
SELECT pg_temp.expect_error('health_web_read', 'SELECT count(*) FROM access.principal_events', '42501', 'web_read cannot read principal audit');

-- Web write: no direct DML anywhere; functions only.
SELECT pg_temp.expect_error('health_web_write',
    $q$INSERT INTO profile.activity_goal_entries (subject_key, move_kcal, steps, recorded_by) VALUES ('default', 1, 1, 'x')$q$,
    '42501', 'web_write cannot insert profile rows directly');
SELECT pg_temp.expect_error('health_web_write',
    $q$INSERT INTO ops.jobs (id, kind, requested_by, reason) VALUES (gen_random_uuid(), 'database_check', 'x', 'xxxxx')$q$,
    '42501', 'web_write cannot insert jobs directly');
SELECT pg_temp.expect_error('health_web_write',
    $q$INSERT INTO health.import_runs (subject_key, status) VALUES ('default', 'running')$q$,
    '42501', 'web_write cannot insert health rows');
SELECT pg_temp.expect_error('health_web_write', $q$UPDATE health.subjects SET display_name = 'x'$q$,
    '42501', 'web_write cannot update subjects directly');
SELECT pg_temp.assert(NOT EXISTS (
    SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname IN (SELECT name FROM app_schemas) AND c.relkind = 'r'
       AND (has_table_privilege('health_web_write', c.oid, 'INSERT') OR has_table_privilege('health_web_write', c.oid, 'UPDATE')
         OR has_table_privilege('health_web_write', c.oid, 'DELETE') OR has_table_privilege('health_web_write', c.oid, 'TRUNCATE'))),
    'web_write has no table DML at all');
SELECT pg_temp.assert(NOT EXISTS (
    SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     CROSS JOIN unnest(ARRAY['health_agent', 'health_web_read']) AS login(name)
     WHERE n.nspname IN (SELECT name FROM app_schemas) AND c.relkind = 'r'
       AND (has_table_privilege(login.name, c.oid, 'INSERT') OR has_table_privilege(login.name, c.oid, 'UPDATE')
         OR has_table_privilege(login.name, c.oid, 'DELETE') OR has_table_privilege(login.name, c.oid, 'TRUNCATE'))),
    'agent and web_read have no table DML at all');

-- Stats writer: wellbeing derived DML yes; health and activity DML no.
SELECT pg_temp.expect_ok('health_stats_writer', 'DELETE FROM wellbeing.sleep_days WHERE false', 'stats_writer deletes derived rows');
SELECT pg_temp.expect_error('health_stats_writer',
    $q$INSERT INTO health.import_runs (subject_key, status) VALUES ('default', 'running')$q$, '42501', 'stats_writer cannot write health');
SELECT pg_temp.expect_error('health_stats_writer', 'DELETE FROM wellbeing.activity_days', '42501',
    'stats_writer cannot change primary activity data');
SELECT pg_temp.expect_error('health_stats_writer',
    $q$SELECT * FROM profile.add_activity_goals('default', 500, 8000, 0, 'worker')$q$, '42501', 'stats_writer cannot write profile');
SELECT pg_temp.expect_error('health_stats_writer', $q$UPDATE ops.jobs SET reason = 'xxxxx'$q$, '42501',
    'stats_writer changes jobs only through functions');

-- =========================================================================================
-- 6. Profile functions: invalid / conflict / saved, per subject
-- =========================================================================================
CREATE TEMP TABLE profile_results (step INTEGER, status TEXT, revision BIGINT);

-- Run one profile call as health_web_write and record its result.
CREATE FUNCTION pg_temp.profile_call(p_step INTEGER, p_sql TEXT) RETURNS void
    LANGUAGE plpgsql AS $$
DECLARE v_status TEXT; v_revision BIGINT;
BEGIN
    SET ROLE health_web_write;
    EXECUTE p_sql INTO v_status, v_revision;
    RESET ROLE;
    INSERT INTO pg_temp.profile_results VALUES (p_step, v_status, v_revision);
END $$;

SELECT pg_temp.profile_call(1, $q$SELECT * FROM profile.add_entry('default', 'birth_date', DATE '1980-06-15', NULL, NULL, 0, 'google:user@example.test')$q$);
SELECT pg_temp.profile_call(2, $q$SELECT * FROM profile.add_entry('default', 'height', NULL, 170.5, DATE '2020-01-01', 0, 'google:user@example.test')$q$);
SELECT pg_temp.profile_call(3, $q$SELECT * FROM profile.add_entry('default', 'height', NULL, 170.5, DATE '2020-01-01',
    (SELECT max(revision) FROM profile.entries WHERE subject_key = 'default'), 'google:user@example.test')$q$);
SELECT pg_temp.profile_call(4, $q$SELECT * FROM profile.add_entry('other', 'birth_date', DATE '1990-01-01', NULL, NULL, 0, 'google:user@example.test')$q$);
SELECT pg_temp.profile_call(5, $q$SELECT * FROM profile.add_entry('default', 'weight', NULL, NULL, NULL, 0, 'google:user@example.test')$q$);
SELECT pg_temp.profile_call(6, $q$SELECT * FROM profile.add_entry('missing', 'birth_date', NULL, NULL, NULL, 0, 'google:user@example.test')$q$);
SELECT pg_temp.profile_call(7, $q$SELECT * FROM profile.add_muscle_mass('default', DATE '2020-01-01', 30.25, 0, 'google:user@example.test')$q$);
SELECT pg_temp.profile_call(8, $q$SELECT * FROM profile.add_muscle_mass('default', DATE '2020-01-01', 31, 0, 'google:user@example.test')$q$);
SELECT pg_temp.profile_call(9, $q$SELECT * FROM profile.add_activity_goals('default', 500, 8000, 0, 'google:user@example.test')$q$);
SELECT pg_temp.profile_call(10, $q$SELECT * FROM profile.add_activity_goals('default', 0, 8000, 1, 'google:user@example.test')$q$);
SELECT pg_temp.profile_call(11, $q$SELECT * FROM profile.add_entry('default', 'height', NULL, 170.555, DATE '2020-01-01', 0, 'google:user@example.test')$q$);

SELECT pg_temp.assert((SELECT status FROM profile_results WHERE step = 1) = 'saved', 'profile: first write saved');
SELECT pg_temp.assert((SELECT status = 'conflict' AND revision = (SELECT revision FROM profile_results WHERE step = 1)
                         FROM profile_results WHERE step = 2), 'profile: stale expected revision -> conflict with current revision');
SELECT pg_temp.assert((SELECT status FROM profile_results WHERE step = 3) = 'saved', 'profile: current expected revision -> saved');
SELECT pg_temp.assert((SELECT status FROM profile_results WHERE step = 4) = 'saved', 'profile: revisions are per subject');
SELECT pg_temp.assert((SELECT status = 'invalid' AND revision IS NULL FROM profile_results WHERE step = 5), 'profile: unknown kind invalid');
SELECT pg_temp.assert((SELECT status FROM profile_results WHERE step = 6) = 'invalid', 'profile: unknown subject invalid');
SELECT pg_temp.assert((SELECT status FROM profile_results WHERE step = 7) = 'saved'
                      AND (SELECT status FROM profile_results WHERE step = 8) = 'conflict', 'muscle mass: saved then conflict');
SELECT pg_temp.assert((SELECT status FROM profile_results WHERE step = 9) = 'saved'
                      AND (SELECT status FROM profile_results WHERE step = 10) = 'invalid', 'activity goals: saved then invalid');
SELECT pg_temp.assert((SELECT status FROM profile_results WHERE step = 11) = 'invalid', 'height with 3 decimals invalid');
SELECT pg_temp.assert((SELECT recorded_by FROM profile.entries ORDER BY revision LIMIT 1) = 'google:user@example.test',
                      'profile records the actor');

-- =========================================================================================
-- 7. Principals
-- =========================================================================================
SELECT pg_temp.expect_ok('health_web_write',
    $q$SELECT access.create_principal('google', '  Admin@Example.TEST ', 'admin', NULL, 'local:admin')$q$, 'admin with NULL subject allowed');
SELECT pg_temp.expect_ok('health_web_write',
    $q$SELECT access.create_principal('google', 'user@example.test', 'user', 'other', 'local:admin')$q$, 'user with subject allowed');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT access.create_principal('google', 'nosubject@example.test', 'user', NULL, 'local:admin')$q$, '22023', 'user without subject rejected');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT access.create_principal('google', 'reader@example.test', 'reader', NULL, 'local:admin')$q$, '22023', 'reader without subject rejected');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT access.create_principal('google', 'user@example.test', 'reader', 'default', 'local:admin')$q$, '23505', 'duplicate identity rejected');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT access.create_principal('local', 'someone@example.test', 'admin', NULL, 'local:admin')$q$, '22023', 'local admin is not stored');
SELECT pg_temp.expect_error('health_migrator',
    $q$INSERT INTO access.principals (auth_method, identity, role, subject_key, created_by, updated_by)
       VALUES ('google', 'direct@example.test', 'user', NULL, 'x', 'x')$q$, '23514', 'table CHECK: user needs a subject');
SELECT pg_temp.expect_ok('health_web_write',
    $q$SELECT access.update_principal((SELECT id FROM access.principals WHERE identity = 'user@example.test'),
                                      'reader', 'default', false, 'local:admin')$q$, 'update_principal');
SELECT pg_temp.assert((SELECT identity FROM access.principals WHERE role = 'admin') = 'admin@example.test',
                      'identity normalized to lower case');
SELECT pg_temp.assert((SELECT count(*) FROM access.principal_events) = 3
                      AND (SELECT array_agg(event ORDER BY id) FROM access.principal_events) = ARRAY['created', 'created', 'updated']
                      AND (SELECT actor FROM access.principal_events ORDER BY id DESC LIMIT 1) = 'local:admin'
                      AND (SELECT enabled FROM access.principal_events ORDER BY id DESC LIMIT 1) = false,
                      'principal audit rows written');

-- =========================================================================================
-- 8. Jobs: request validation, idempotency, capacity, worker transitions
-- =========================================================================================
SELECT pg_temp.expect_ok('health_web_write',
    $q$SELECT ops.request_job('00000000-0000-4000-8000-000000000001', 'database_check', NULL, NULL, 'local:admin', 'synthetic check')$q$,
    'request database_check');
SELECT pg_temp.expect_ok('health_web_write',
    $q$SELECT ops.request_job('00000000-0000-4000-8000-000000000001', 'database_check', NULL, '{}', 'local:admin', 'synthetic check')$q$,
    'identical request is idempotent');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT ops.request_job('00000000-0000-4000-8000-000000000001', 'validate_clinical', NULL, NULL, 'local:admin', 'synthetic check')$q$,
    '23505', 'conflicting request with same id rejected');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT ops.request_job(gen_random_uuid(), 'refresh_wellbeing', NULL, '{"metric":"sleep"}', 'local:admin', 'synthetic refresh')$q$,
    '22023', 'refresh_wellbeing needs a subject');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT ops.request_job(gen_random_uuid(), 'refresh_wellbeing', 'default', '{"metric":"mood"}', 'local:admin', 'synthetic refresh')$q$,
    '22023', 'refresh_wellbeing metric vocabulary');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT ops.request_job(gen_random_uuid(), 'refresh_wellbeing', 'default', '{"metric":"sleep","start":"2020-01-01"}', 'local:admin', 'synthetic refresh')$q$,
    '22023', 'refresh_wellbeing range needs start and end');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT ops.request_job(gen_random_uuid(), 'refresh_wellbeing', 'default', '{"metric":"sleep","start":"2020-02-31","end":"2020-03-01"}', 'local:admin', 'synthetic refresh')$q$,
    '22023', 'refresh_wellbeing rejects invalid dates');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT ops.request_job(gen_random_uuid(), 'shell', NULL, NULL, 'local:admin', 'synthetic refresh')$q$,
    '22023', 'unknown job kind rejected');
SELECT pg_temp.expect_ok('health_web_write',
    $q$SELECT ops.request_job('00000000-0000-4000-8000-000000000002', 'refresh_wellbeing', 'default',
                              '{"metric":"weight","start":"2020-01-01","end":"2020-01-31"}', 'local:admin', 'synthetic refresh')$q$,
    'request refresh_wellbeing with range');
SELECT pg_temp.expect_ok('health_web_write',
    $q$SELECT ops.request_job('00000000-0000-4000-8000-000000000003', 'validate_clinical', 'other', NULL, 'local:admin', 'synthetic check')$q$,
    'request validate_clinical');
SELECT pg_temp.expect_ok('health_web_write',
    $q$SELECT ops.request_job('00000000-0000-4000-8000-000000000004', 'refresh_wellbeing', 'other', '{"metric":"all"}', 'local:admin', 'synthetic refresh')$q$,
    'request fourth job');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT ops.request_job(gen_random_uuid(), 'database_check', NULL, NULL, 'local:admin', 'synthetic check')$q$,
    '53400', 'queue capacity of 4 enforced');
SELECT pg_temp.expect_ok('health_web_write',
    $q$SELECT ops.cancel_job('00000000-0000-4000-8000-000000000004', 'local:admin', 'no longer needed')$q$, 'cancel queued job');

DO $$
DECLARE v_job ops.jobs;
BEGIN
    SET ROLE health_stats_writer;
    v_job := ops.start_next_job('worker:test');
    PERFORM ops.finish_job(v_job.id, 'succeeded', NULL, 'worker:test');
    v_job := ops.start_next_job('worker:test', '00000000-0000-4000-8000-000000000002');
    RESET ROLE;
    PERFORM pg_temp.assert((SELECT state FROM ops.jobs WHERE id = '00000000-0000-4000-8000-000000000001') = 'succeeded',
                           'worker ran the oldest job');
    PERFORM pg_temp.assert(v_job.params ->> 'metric' = 'weight' AND v_job.state = 'running', 'worker claims a specific job and sees its params');
    PERFORM pg_temp.expect_error('health_web_write',
        $q$SELECT ops.cancel_job('00000000-0000-4000-8000-000000000002', 'local:admin', 'too late now')$q$, '22023',
        'running job cannot be cancelled');
    SET ROLE health_stats_writer;
    PERFORM ops.recover_interrupted_jobs('worker:test');
    RESET ROLE;
    PERFORM pg_temp.assert((SELECT state || '/' || error_code FROM ops.jobs WHERE id = '00000000-0000-4000-8000-000000000002')
                           = 'failed/worker_interrupted', 'interrupted job recovered as failed');
    PERFORM pg_temp.assert((SELECT array_agg(event ORDER BY id) FROM ops.job_events
                             WHERE job_id = '00000000-0000-4000-8000-000000000001') = ARRAY['queued', 'running', 'succeeded'],
                           'job audit trail');
END $$;

-- =========================================================================================
-- 9. Structure: FK indexes, JSONB checks, enum checks
-- =========================================================================================
-- Every FK is supported by a non-partial index: either the FK columns are the leading
-- index columns (any order), or the index leads with the FK's first column when that is
-- a row id (composite (id, subject_key) FKs: the id alone is already selective).
DO $$
DECLARE v_missing TEXT;
BEGIN
    SELECT string_agg(c.conrelid::regclass || ' ' || c.conname, ', ') INTO v_missing
      FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace
     WHERE c.contype = 'f' AND n.nspname IN (SELECT name FROM app_schemas)
       AND NOT EXISTS (
           SELECT 1 FROM pg_index i
            WHERE i.indrelid = c.conrelid AND i.indpred IS NULL
              AND ((SELECT array_agg(k ORDER BY k) FROM unnest((i.indkey::int2[])[0:cardinality(c.conkey) - 1]) k)
                     = (SELECT array_agg(k ORDER BY k) FROM unnest(c.conkey) k)
                   OR (i.indkey[0] = c.conkey[1]
                       AND (SELECT attname FROM pg_attribute WHERE attrelid = c.conrelid AND attnum = c.conkey[1]) <> 'subject_key')));
    PERFORM pg_temp.assert(v_missing IS NULL, 'every FK is indexed' || COALESCE(' (missing: ' || v_missing || ')', ''));
END $$;

-- Every JSONB column has a type check and a size bound.
DO $$
DECLARE v_missing TEXT;
BEGIN
    SELECT string_agg(a.attrelid::regclass || '.' || a.attname, ', ') INTO v_missing
      FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname IN (SELECT name FROM app_schemas) AND c.relkind = 'r' AND a.attnum > 0 AND NOT a.attisdropped
       AND a.atttypid = 'jsonb'::regtype
       AND NOT EXISTS (
           SELECT 1 FROM pg_constraint k
            WHERE k.conrelid = a.attrelid AND k.contype = 'c' AND a.attnum = ANY (k.conkey)
              AND pg_get_constraintdef(k.oid) LIKE '%jsonb_typeof%' AND pg_get_constraintdef(k.oid) LIKE '%octet_length%');
    PERFORM pg_temp.assert(v_missing IS NULL, 'every JSONB column has type and size checks' || COALESCE(' (missing: ' || v_missing || ')', ''));
END $$;

-- Actor columns allow 320 characters.
SELECT pg_temp.expect_ok('health_web_write',
    format($q$SELECT * FROM profile.add_activity_goals('default', 600, 9000, (SELECT max(revision) FROM profile.activity_goal_entries WHERE subject_key = 'default'), %L)$q$,
           'google:' || repeat('a', 300) || '@example.test'),
    'actor of 320 characters accepted');

-- =========================================================================================
-- 10. Filed document deletion (snapshot check, subject scoping, receipt)
-- =========================================================================================
INSERT INTO intake.documents (id, subject_key, sha256, filename, media_type, original, pages, extraction_method)
VALUES ('00000000-0000-4000-8000-0000000000d1', 'default', repeat('9', 64), 'synthetic.md', 'text/markdown',
        convert_to('synthetic', 'UTF8'), '["synthetic page"]', 'synthetic');
INSERT INTO intake.proposals (document_id, revision, subject_key, sha256, payload)
VALUES ('00000000-0000-4000-8000-0000000000d1', 1, 'default', repeat('8', 64), '{}');
INSERT INTO health.source_files (subject_key, path, sha256, bytes, kind)
VALUES ('default', 'intake/synthetic.md', repeat('9', 64), 9, 'unverified_document');
INSERT INTO health.documents (subject_key, source_file_id, kind, content, trust_note)
SELECT 'default', id, 'unverified_document', 'synthetic', 'Synthetic test document.'
  FROM health.source_files WHERE path = 'intake/synthetic.md';

DO $$
DECLARE v_doc BIGINT;
BEGIN
    SELECT d.id INTO v_doc FROM health.documents d JOIN health.source_files f ON f.id = d.source_file_id
     WHERE f.path = 'intake/synthetic.md';
    PERFORM pg_temp.expect_error('health_web_write', format(
        $q$SELECT health.delete_filed_document('other', %s, %L, 1, %L, false, 'synthetic.md', 'local:admin', 'synthetic removal')$q$,
        v_doc, repeat('9', 64), repeat('8', 64)), '22023', 'deletion is scoped to the subject');
    PERFORM pg_temp.expect_error('health_web_write', format(
        $q$SELECT health.delete_filed_document('default', %s, %L, 2, %L, false, 'synthetic.md', 'local:admin', 'synthetic removal')$q$,
        v_doc, repeat('9', 64), repeat('8', 64)), '40001', 'stale deletion snapshot rejected');
    PERFORM pg_temp.expect_ok('health_web_write', format(
        $q$SELECT health.delete_filed_document('default', %s, %L, 1, %L, false, 'synthetic.md', 'local:admin', 'synthetic removal')$q$,
        v_doc, repeat('9', 64), repeat('8', 64)), 'filed document deleted');
    PERFORM pg_temp.assert((SELECT deleted_by || '/' || subject_key FROM health.document_deletions) = 'local:admin/default',
                           'deletion receipt written with actor and subject');
END $$;

ROLLBACK;

\echo 'ALL BASELINE CHECKS PASSED'
