-- =====================================================================================
-- 001_baseline.sql — Health Assist baseline schema
-- =====================================================================================
--
-- This file replaces legacy migrations 001–034 (see docs/spec/data-model.md §9 and
-- docs/spec/legacy-mapping.md). It runs as health_migrator, which owns every object,
-- inside one transaction started by the migration runner. Forward migrations start at 002.
--
-- Layout
--   0. Guard, default privileges, schemas
--   1. ops.lock_ids     — advisory lock registry (used by functions below)
--   2. health           — subjects, evidence, documents, filed intake results, deletions
--   3. intake           — uploads and review data kept for existing data (rebuilt later)
--   4. health (filed)   — accepted intakes and their clinical tables, deletion receipts
--   5. assay            — reviewed assay mappings (global definitions)
--   6. profile          — per-subject revisioned profile and its write functions
--   7. wellbeing        — derived daily stats (rebuilt) and primary activity data (carried)
--   8. access           — web principals and their audit
--   9. ops              — job queue, request/cancel and worker functions
--  10. Privileges
--
-- Conventions
--   * Every subject-owned top-level table has subject_key NOT NULL REFERENCES health.subjects.
--     Child tables carry subject_key too, with composite FKs (parent_id, subject_key), so a
--     row can never point at a parent that belongs to another subject.
--   * Every FK column set is the leading part of some index.
--   * JSONB columns have a jsonb_typeof check and an octet_length size bound.
--   * Actor / audit columns allow 320 characters ("google:<email>" or "local:<user>").
--   * SECURITY DEFINER functions: SET search_path = pg_catalog, <schema>; validate input;
--     EXECUTE revoked from PUBLIC and granted explicitly in section 10.
--   * No function or view names a subject; the only literal subject key is the seed row.
-- =====================================================================================


-- =====================================================================================
-- 0. Guard, default privileges, schemas
-- =====================================================================================

DO $guard$
BEGIN
    IF current_user <> 'health_migrator' THEN
        RAISE EXCEPTION 'the baseline must be applied as health_migrator (current user: %)', current_user;
    END IF;
END
$guard$;

-- Functions created by the migrator from now on are not executable by PUBLIC.
ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;

CREATE SCHEMA health;
CREATE SCHEMA intake;
CREATE SCHEMA assay;
CREATE SCHEMA wellbeing;
CREATE SCHEMA profile;
CREATE SCHEMA access;
CREATE SCHEMA ops;

COMMENT ON SCHEMA health    IS 'Core evidence: subjects, source files/records, observations, documents, filed intake results, deletion receipts, schema_migrations';
COMMENT ON SCHEMA intake    IS 'Uploaded originals, extraction proposals, review decisions and chat cards (kept for existing data; intake is rebuilt later)';
COMMENT ON SCHEMA assay     IS 'Reviewed mappings from intake lab results to canonical metrics (global definitions)';
COMMENT ON SCHEMA wellbeing IS 'Derived daily wellbeing stats (sleep, weight, BP, heart rate) and primary imported activity data';
COMMENT ON SCHEMA profile   IS 'Per-subject, append-only, revisioned profile: birth date, height, muscle mass, activity goals';
COMMENT ON SCHEMA access    IS 'Web principals (who may sign in, with which role and subject) and their audit';
COMMENT ON SCHEMA ops       IS 'Operator job queue, job audit and the advisory lock registry';

-- Migration bookkeeping. The runner inserts one row per applied file and refuses a
-- changed checksum.
CREATE TABLE health.schema_migrations (
    version    TEXT PRIMARY KEY CHECK (version ~ '^[0-9]{3}_[a-z0-9_]{1,100}$'),
    sha256     TEXT NOT NULL CHECK (sha256 ~ '^[a-f0-9]{64}$'),
    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
COMMENT ON TABLE health.schema_migrations IS 'One row per applied schema file (version = file stem, sha256 = file checksum)';


-- =====================================================================================
-- 1. Advisory lock registry
-- =====================================================================================
-- Every advisory lock id used by functions or application code is registered here so
-- that no two features share an id. Code looks ids up by name with ops.lock_id().

CREATE TABLE ops.lock_ids (
    name    TEXT PRIMARY KEY CHECK (name ~ '^[a-z][a-z0-9_]{0,62}$'),
    lock_id BIGINT NOT NULL UNIQUE,
    purpose TEXT NOT NULL CHECK (length(purpose) BETWEEN 1 AND 200)
);
COMMENT ON TABLE ops.lock_ids IS 'Registry of advisory lock ids (name -> id); one id per feature';

INSERT INTO ops.lock_ids (name, lock_id, purpose) VALUES
    ('migrations',                72419301, 'schema migration runner'),
    ('clinical_filing',           72419302, 'clinical document filing, deletion and clinical import'),
    ('wellbeing_import',          72419303, 'wellbeing observation import'),
    ('ops_worker',                72419304, 'single job worker (session-level lock)'),
    ('ops_queue',                 72419305, 'job requests and cancellations'),
    ('assay_review',              72419306, 'assay mapping proposals and review'),
    ('sleep_refresh',             72419326, 'sleep stats refresh'),
    ('profile_entries',           72419327, 'profile birth date / height writes'),
    ('weight_refresh',            72419328, 'weight stats refresh'),
    ('profile_muscle_mass',       72419329, 'profile muscle mass writes'),
    ('profile_activity_goals',    72419330, 'profile activity goal writes'),
    ('activity_import',           72419331, 'activity day and workout import'),
    ('activity_hour_import',      72419332, 'hourly activity import'),
    ('heart_rate_refresh',        72419333, 'heart-rate stats refresh'),
    ('workout_heart_rate_import', 72419334, 'workout heart-rate import'),
    ('bp_refresh',                72419335, 'blood pressure stats refresh'),
    ('subjects',                  72419340, 'subject administration'),
    ('access_principals',         72419341, 'web principal administration');

-- Look up a registered lock id; raises if the name is unknown (never silently skips a lock).
CREATE FUNCTION ops.lock_id(p_name TEXT) RETURNS BIGINT
    LANGUAGE plpgsql STABLE
    SET search_path = pg_catalog, ops
AS $$
DECLARE v_id BIGINT;
BEGIN
    SELECT l.lock_id INTO v_id FROM ops.lock_ids l WHERE l.name = p_name;
    IF v_id IS NULL THEN
        RAISE EXCEPTION 'unknown advisory lock name %', p_name USING ERRCODE = '22023';
    END IF;
    RETURN v_id;
END
$$;


-- =====================================================================================
-- 2. health: subjects and evidence
-- =====================================================================================

-- ---- Subjects -----------------------------------------------------------------------
-- A subject is a person whose data is stored. Exactly one subject is the default; it is
-- used whenever no subject is chosen. home_timezone (IANA) is the fallback for wellbeing
-- rows whose device offset is missing.
CREATE TABLE health.subjects (
    subject_key   TEXT PRIMARY KEY CHECK (subject_key ~ '^[a-z0-9][a-z0-9_-]{0,62}$'),
    display_name  TEXT NOT NULL CHECK (length(btrim(display_name)) BETWEEN 1 AND 200),
    is_default    BOOLEAN NOT NULL DEFAULT false,
    home_timezone TEXT NOT NULL DEFAULT 'UTC' CHECK (length(home_timezone) BETWEEN 1 AND 64),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_by    TEXT NOT NULL CHECK (length(created_by) BETWEEN 1 AND 320),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by    TEXT NOT NULL CHECK (length(updated_by) BETWEEN 1 AND 320)
);
COMMENT ON TABLE health.subjects IS 'People whose data is stored; exactly one is_default';

-- At most one default (index); at least one default (deferred constraint trigger below).
CREATE UNIQUE INDEX subjects_one_default ON health.subjects (is_default) WHERE is_default;

CREATE FUNCTION health.is_valid_timezone(p_zone TEXT) RETURNS BOOLEAN
    LANGUAGE sql STABLE
    SET search_path = pg_catalog
AS $$
    SELECT p_zone IS NOT NULL AND EXISTS (SELECT 1 FROM pg_catalog.pg_timezone_names WHERE name = p_zone)
$$;

CREATE FUNCTION health.check_subject_timezone() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, health
AS $$
BEGIN
    IF NOT health.is_valid_timezone(NEW.home_timezone) THEN
        RAISE EXCEPTION 'home_timezone must be an IANA time zone name' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER subjects_valid_timezone
    BEFORE INSERT OR UPDATE OF home_timezone ON health.subjects
    FOR EACH ROW EXECUTE FUNCTION health.check_subject_timezone();

CREATE FUNCTION health.check_one_default_subject() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, health
AS $$
BEGIN
    IF (SELECT count(*) FROM health.subjects WHERE is_default) <> 1 THEN
        RAISE EXCEPTION 'exactly one subject must be the default' USING ERRCODE = '23514';
    END IF;
    RETURN NULL;
END
$$;

CREATE CONSTRAINT TRIGGER subjects_exactly_one_default
    AFTER INSERT OR UPDATE OR DELETE ON health.subjects
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION health.check_one_default_subject();

-- The only seeded data row. Bundle import maps the bundle's subject to it.
INSERT INTO health.subjects (subject_key, display_name, is_default, home_timezone, created_by, updated_by)
VALUES ('default', 'Default', true, 'UTC', 'baseline', 'baseline');

-- ---- Import runs --------------------------------------------------------------------
-- One row per import execution (clinical bundle, device export, ...), with a summary.
CREATE TABLE health.import_runs (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    subject_key  TEXT NOT NULL REFERENCES health.subjects,
    started_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ,
    status       TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed')),
    summary      JSONB NOT NULL DEFAULT '{}'
                 CHECK (jsonb_typeof(summary) = 'object' AND octet_length(summary::text) <= 65536),
    UNIQUE (id, subject_key),
    CHECK (completed_at IS NULL OR completed_at >= started_at)
);
COMMENT ON TABLE health.import_runs IS 'One row per import execution with status and summary counts';
CREATE INDEX import_runs_recent ON health.import_runs (subject_key, started_at DESC, id DESC);

-- ---- Source files -------------------------------------------------------------------
-- One imported file (document, export file, activity bundle part). Hash and size are kept
-- so every value can be traced to the exact bytes it came from.
CREATE TABLE health.source_files (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    subject_key     TEXT NOT NULL REFERENCES health.subjects,
    path            TEXT NOT NULL CHECK (length(path) BETWEEN 1 AND 1024),
    sha256          TEXT NOT NULL CHECK (sha256 ~ '^[a-f0-9]{64}$'),
    bytes           BIGINT NOT NULL CHECK (bytes >= 0),
    -- kind keeps the source's own category label verbatim (provenance), e.g. a device export folder name.
    kind            TEXT NOT NULL CHECK (kind ~ '^[^[:cntrl:]]{1,200}$' AND kind = btrim(kind)),
    imported_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    evidence_domain TEXT NOT NULL DEFAULT 'clinical' CHECK (evidence_domain IN ('clinical', 'wellbeing')),
    ingest_source   TEXT NOT NULL DEFAULT 'reviewed_medical'
                    CHECK (ingest_source IN ('reviewed_medical', 'huawei_health_export')),
    source_status   TEXT NOT NULL DEFAULT 'reviewed_import'
                    CHECK (source_status ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,99}$'),
    duplicate_of    TEXT CHECK (length(duplicate_of) <= 1024),
    source_error    TEXT CHECK (length(source_error) <= 2000),
    record_count    BIGINT NOT NULL DEFAULT 0 CHECK (record_count >= 0),
    import_run_id   BIGINT,
    UNIQUE (subject_key, path),
    UNIQUE (id, subject_key),
    FOREIGN KEY (import_run_id, subject_key) REFERENCES health.import_runs (id, subject_key)
);
COMMENT ON TABLE health.source_files IS 'One imported file: path, sha256, size, domain and ingest source';
CREATE INDEX source_files_import_run ON health.source_files (import_run_id, subject_key);

-- ---- Source records -----------------------------------------------------------------
-- One raw record inside a file, with its raw payload and time fields exactly as received.
-- timezone_name is the device's fixed UTC offset string (e.g. '+0100'), NULL if unknown.
CREATE TABLE health.source_records (
    id               BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    subject_key      TEXT NOT NULL,
    source_file_id   BIGINT NOT NULL,
    record_key       TEXT NOT NULL CHECK (length(record_key) BETWEEN 1 AND 500),
    record_hash      TEXT NOT NULL CHECK (record_hash ~ '^[a-f0-9]{64}$'),
    type_code        TEXT NOT NULL CHECK (length(type_code) BETWEEN 1 AND 200),
    device_code      TEXT CHECK (length(device_code) <= 200),
    source_code      TEXT CHECK (length(source_code) <= 200),
    source_version   TEXT CHECK (length(source_version) <= 200),
    collection_date  DATE,
    collection_local TIMESTAMP,
    timezone_name    TEXT CHECK (length(timezone_name) <= 64),
    start_at         TIMESTAMPTZ,
    end_at           TIMESTAMPTZ,
    time_precision   TEXT NOT NULL CHECK (time_precision IN ('day', 'minute', 'second', 'millisecond', 'unknown')),
    payload          JSONB NOT NULL
                     CHECK (jsonb_typeof(payload) IN ('object', 'array') AND octet_length(payload::text) <= 1048576),
    record_index     BIGINT,
    native_id        TEXT CHECK (length(native_id) <= 500),
    record_version   BIGINT,
    start_epoch_ms   BIGINT,
    end_epoch_ms     BIGINT,
    UNIQUE (source_file_id, record_key),
    UNIQUE (id, subject_key),
    FOREIGN KEY (source_file_id, subject_key) REFERENCES health.source_files (id, subject_key),
    CHECK (end_at IS NULL OR start_at IS NULL OR end_at >= start_at),
    CHECK (end_epoch_ms IS NULL OR start_epoch_ms IS NULL OR end_epoch_ms >= start_epoch_ms)
);
COMMENT ON TABLE health.source_records IS 'One raw record in a source file, payload and time fields as received';
CREATE UNIQUE INDEX source_records_file_index ON health.source_records (source_file_id, record_index)
    WHERE record_index IS NOT NULL;
CREATE INDEX source_records_type ON health.source_records (type_code);

-- ---- Observations -------------------------------------------------------------------
-- One normalized value. Raw unit, qualifier, reference text, origin, quality and time
-- precision are kept so that estimates, patient reports and measured values stay apart.
-- semantic_key is the import's dedup hash (idempotent re-import).
CREATE TABLE health.observations (
    id               BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    subject_key      TEXT NOT NULL REFERENCES health.subjects,
    semantic_key     TEXT NOT NULL CHECK (semantic_key ~ '^[a-f0-9]{64}$'),
    metric           TEXT NOT NULL CHECK (metric ~ '^[a-z][a-z0-9_.]*$' AND length(metric) <= 200),
    value_num        NUMERIC CHECK (value_num IS NULL OR value_num::text NOT IN ('NaN', 'Infinity', '-Infinity')),
    value_text       TEXT CHECK (length(value_text) <= 10000),
    qualifier        TEXT NOT NULL DEFAULT '=' CHECK (qualifier IN ('=', '<', '<=', '>', '>=')),
    unit             TEXT CHECK (length(unit) <= 100),
    raw_unit         TEXT CHECK (length(raw_unit) <= 100),
    unit_status      TEXT NOT NULL CHECK (unit_status IN ('confirmed', 'unverified')),
    origin           TEXT NOT NULL
                     CHECK (origin IN ('clinical', 'estimated', 'unknown', 'manual', 'device', 'patient_reported')),
    quality_status   TEXT NOT NULL CHECK (quality_status IN ('valid', 'flagged', 'unverified', 'ambiguous')),
    reference_text   TEXT CHECK (length(reference_text) <= 2000),
    collection_date  DATE,
    collection_local TIMESTAMP,
    timezone_name    TEXT CHECK (length(timezone_name) <= 64),
    start_at         TIMESTAMPTZ,
    end_at           TIMESTAMPTZ,
    time_precision   TEXT NOT NULL CHECK (time_precision IN ('day', 'minute', 'second', 'millisecond', 'unknown')),
    is_preferred     BOOLEAN NOT NULL DEFAULT true,
    device_code      TEXT CHECK (length(device_code) <= 200),
    source_code      TEXT CHECK (length(source_code) <= 200),
    flags            JSONB NOT NULL DEFAULT '{}'
                     CHECK (jsonb_typeof(flags) IN ('object', 'array') AND octet_length(flags::text) <= 16384),
    evidence_domain  TEXT NOT NULL DEFAULT 'clinical' CHECK (evidence_domain IN ('clinical', 'wellbeing')),
    ingest_source    TEXT NOT NULL DEFAULT 'reviewed_medical'
                     CHECK (ingest_source IN ('reviewed_medical', 'huawei_health_export')),
    series_key       TEXT CHECK (length(series_key) <= 200),
    version          BIGINT,
    start_epoch_ms   BIGINT,
    end_epoch_ms     BIGINT,
    UNIQUE (subject_key, semantic_key),
    UNIQUE (id, subject_key),
    CHECK (value_num IS NOT NULL OR value_text IS NOT NULL),
    CHECK (collection_date IS NOT NULL OR start_at IS NOT NULL),
    CHECK (end_at IS NULL OR start_at IS NULL OR end_at >= start_at),
    CHECK (end_epoch_ms IS NULL OR start_epoch_ms IS NULL OR end_epoch_ms >= start_epoch_ms)
);
COMMENT ON TABLE health.observations IS 'Normalized values (clinical or wellbeing) with unit, qualifier, origin, quality and time precision';
CREATE INDEX observations_metric_date ON health.observations (subject_key, metric, collection_date);
CREATE INDEX observations_metric_time ON health.observations (subject_key, metric, start_at);
CREATE INDEX observations_series_version ON health.observations (subject_key, series_key, version)
    WHERE series_key IS NOT NULL;
CREATE INDEX observations_wellbeing_time ON health.observations (subject_key, metric, start_at DESC, id)
    WHERE evidence_domain = 'wellbeing' AND is_preferred;

-- ---- Observation provenance ---------------------------------------------------------
-- Links each observation to the raw record(s) it was read from. Both sides must belong to
-- the same subject (composite FKs).
CREATE TABLE health.observation_sources (
    observation_id BIGINT NOT NULL,
    record_id      BIGINT NOT NULL,
    subject_key    TEXT NOT NULL,
    PRIMARY KEY (observation_id, record_id),
    FOREIGN KEY (observation_id, subject_key) REFERENCES health.observations (id, subject_key),
    FOREIGN KEY (record_id, subject_key) REFERENCES health.source_records (id, subject_key)
);
COMMENT ON TABLE health.observation_sources IS 'Observation -> source record provenance (many-to-many, same subject)';
CREATE INDEX observation_sources_record ON health.observation_sources (record_id, observation_id);

-- ---- Quality issues -----------------------------------------------------------------
-- Import diagnostics for a file or record (e.g. unparseable value, duplicate).
CREATE TABLE health.quality_issues (
    issue_key       TEXT PRIMARY KEY CHECK (issue_key ~ '^[a-f0-9]{64}$'),
    subject_key     TEXT NOT NULL REFERENCES health.subjects,
    source_file_id  BIGINT,
    record_id       BIGINT,
    code            TEXT NOT NULL CHECK (length(code) BETWEEN 1 AND 200),
    detail          JSONB NOT NULL
                    CHECK (jsonb_typeof(detail) IN ('object', 'array') AND octet_length(detail::text) <= 16384),
    evidence_domain TEXT NOT NULL DEFAULT 'clinical' CHECK (evidence_domain IN ('clinical', 'wellbeing')),
    ingest_source   TEXT NOT NULL DEFAULT 'reviewed_medical'
                    CHECK (ingest_source IN ('reviewed_medical', 'huawei_health_export')),
    FOREIGN KEY (source_file_id, subject_key) REFERENCES health.source_files (id, subject_key),
    FOREIGN KEY (record_id, subject_key) REFERENCES health.source_records (id, subject_key)
);
COMMENT ON TABLE health.quality_issues IS 'Import diagnostics for a file or record';
CREATE INDEX quality_issues_subject ON health.quality_issues (subject_key, evidence_domain, ingest_source);
CREATE INDEX quality_issues_file ON health.quality_issues (source_file_id, subject_key);
CREATE INDEX quality_issues_record ON health.quality_issues (record_id, subject_key);

-- ---- Documents ----------------------------------------------------------------------
-- Filed document text (transcription or OCR) for one source file, with a trust note that
-- tells readers how far the text can be relied on.
CREATE TABLE health.documents (
    id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    subject_key    TEXT NOT NULL,
    source_file_id BIGINT NOT NULL UNIQUE,
    kind           TEXT NOT NULL CHECK (kind ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,99}$'),
    content        TEXT NOT NULL CHECK (octet_length(content) <= 10485760),
    trust_note     TEXT NOT NULL CHECK (length(trust_note) BETWEEN 1 AND 2000),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (id, subject_key),
    FOREIGN KEY (source_file_id, subject_key) REFERENCES health.source_files (id, subject_key)
);
COMMENT ON TABLE health.documents IS 'Filed document text for one source file, with a trust note';
CREATE INDEX documents_subject ON health.documents (subject_key, kind);

-- ---- Clinical-only exact values -----------------------------------------------------
-- The only source for pooled clinical summaries: clinical, exact ('='), numeric,
-- preferred, valid, confirmed unit, and measured origins only (no estimates or patient
-- reports). Explicit column list so later columns are not exposed by accident.
CREATE VIEW health.exact_observations AS
SELECT o.id, o.subject_key, o.semantic_key, o.metric, o.value_num, o.unit, o.raw_unit, o.unit_status,
       o.qualifier, o.origin, o.quality_status, o.reference_text, o.collection_date, o.collection_local,
       o.timezone_name, o.start_at, o.end_at, o.time_precision, o.device_code, o.source_code,
       o.series_key, o.version, o.ingest_source
  FROM health.observations o
 WHERE o.evidence_domain = 'clinical'
   AND o.qualifier = '='
   AND o.value_num IS NOT NULL
   AND o.is_preferred
   AND o.quality_status = 'valid'
   AND o.unit_status = 'confirmed'
   AND o.origin IN ('clinical', 'device', 'manual');
COMMENT ON VIEW health.exact_observations IS 'Clinical exact numeric values eligible for pooled summaries (measured origins only)';


-- =====================================================================================
-- 3. intake: uploads and review (kept for existing data; no write functions yet)
-- =====================================================================================

-- Uploaded original file with its page text.
CREATE TABLE intake.documents (
    id                UUID PRIMARY KEY,
    subject_key       TEXT NOT NULL REFERENCES health.subjects,
    sha256            TEXT NOT NULL CHECK (sha256 ~ '^[a-f0-9]{64}$'),
    filename          TEXT NOT NULL CHECK (length(filename) BETWEEN 1 AND 255),
    media_type        TEXT NOT NULL
                      CHECK (media_type IN ('application/pdf', 'image/jpeg', 'image/png', 'text/markdown')),
    original          BYTEA NOT NULL CHECK (octet_length(original) BETWEEN 1 AND 10485760),
    pages             JSONB NOT NULL
                      CHECK (jsonb_typeof(pages) = 'array' AND jsonb_array_length(pages) BETWEEN 1 AND 30
                             AND octet_length(pages::text) <= 2097152),
    extraction_method TEXT NOT NULL CHECK (length(extraction_method) BETWEEN 1 AND 100),
    received_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (subject_key, sha256),
    UNIQUE (id, subject_key)
);
COMMENT ON TABLE intake.documents IS 'Uploaded original document (bytes and page text)';

-- Extraction proposal, one per revision of an upload.
CREATE TABLE intake.proposals (
    document_id UUID NOT NULL,
    revision    INTEGER NOT NULL CHECK (revision > 0),
    subject_key TEXT NOT NULL,
    sha256      TEXT NOT NULL CHECK (sha256 ~ '^[a-f0-9]{64}$'),
    payload     JSONB NOT NULL
                CHECK (jsonb_typeof(payload) = 'object' AND octet_length(payload::text) <= 262144),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (document_id, revision),
    UNIQUE (document_id, sha256),
    UNIQUE (document_id, revision, subject_key),
    FOREIGN KEY (document_id, subject_key) REFERENCES intake.documents (id, subject_key)
);
COMMENT ON TABLE intake.proposals IS 'Extraction proposal per upload revision';

-- Review decision on a proposal revision.
CREATE TABLE intake.decisions (
    id                          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    document_id                 UUID NOT NULL,
    revision                    INTEGER NOT NULL,
    subject_key                 TEXT NOT NULL,
    proposal_sha256             TEXT NOT NULL CHECK (proposal_sha256 ~ '^[a-f0-9]{64}$'),
    decision                    TEXT NOT NULL CHECK (decision IN ('accept', 'reject', 'defer', 'correct')),
    reviewer                    TEXT NOT NULL CHECK (length(reviewer) BETWEEN 1 AND 320),
    reason                      TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 2000),
    clarifications_acknowledged BOOLEAN NOT NULL DEFAULT false,
    decided_at                  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (id, subject_key),
    FOREIGN KEY (document_id, revision, subject_key) REFERENCES intake.proposals (document_id, revision, subject_key)
);
COMMENT ON TABLE intake.decisions IS 'accept/reject/defer/correct decision on a proposal revision';
CREATE INDEX decisions_proposal ON intake.decisions (document_id, revision, subject_key);

-- Chat review card bound to a proposal and source hash (legacy Telegram review).
CREATE TABLE intake.review_cards (
    id               UUID PRIMARY KEY,
    document_id      UUID NOT NULL,
    revision         INTEGER NOT NULL,
    subject_key      TEXT NOT NULL,
    source_sha256    TEXT NOT NULL CHECK (source_sha256 ~ '^[a-f0-9]{64}$'),
    proposal_sha256  TEXT NOT NULL CHECK (proposal_sha256 ~ '^[a-f0-9]{64}$'),
    telegram_user_id TEXT NOT NULL CHECK (telegram_user_id ~ '^[0-9]{1,20}$'),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at       TIMESTAMPTZ NOT NULL DEFAULT now() + interval '30 minutes',
    UNIQUE (id, subject_key),
    FOREIGN KEY (document_id, revision, subject_key) REFERENCES intake.proposals (document_id, revision, subject_key)
);
COMMENT ON TABLE intake.review_cards IS 'Chat review card for a proposal revision';
CREATE INDEX review_cards_proposal ON intake.review_cards (document_id, revision, subject_key);

-- Accept/reject tap on a review card.
CREATE TABLE intake.review_intents (
    id               BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    card_id          UUID NOT NULL UNIQUE,
    subject_key      TEXT NOT NULL,
    choice           TEXT NOT NULL CHECK (choice IN ('accept', 'reject')),
    telegram_user_id TEXT NOT NULL CHECK (telegram_user_id ~ '^[0-9]{1,20}$'),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (card_id, subject_key) REFERENCES intake.review_cards (id, subject_key)
);
COMMENT ON TABLE intake.review_intents IS 'Accept/reject tap on a chat review card';


-- =====================================================================================
-- 4. health: filed intake results and deletion receipts
-- =====================================================================================

-- Snapshot of an accepted proposal, bound to its decision and the filed source file.
CREATE TABLE health.accepted_intakes (
    document_id     UUID PRIMARY KEY,
    subject_key     TEXT NOT NULL,
    revision        INTEGER NOT NULL,
    proposal_sha256 TEXT NOT NULL CHECK (proposal_sha256 ~ '^[a-f0-9]{64}$'),
    source_file_id  BIGINT NOT NULL UNIQUE,
    decision_id     BIGINT NOT NULL UNIQUE,
    payload         JSONB NOT NULL
                    CHECK (jsonb_typeof(payload) = 'object' AND octet_length(payload::text) <= 262144),
    UNIQUE (document_id, subject_key),
    FOREIGN KEY (document_id, subject_key) REFERENCES intake.documents (id, subject_key),
    FOREIGN KEY (document_id, revision, subject_key) REFERENCES intake.proposals (document_id, revision, subject_key),
    FOREIGN KEY (source_file_id, subject_key) REFERENCES health.source_files (id, subject_key),
    FOREIGN KEY (decision_id, subject_key) REFERENCES intake.decisions (id, subject_key)
);
COMMENT ON TABLE health.accepted_intakes IS 'Accepted proposal snapshot, bound to decision and filed source file';
CREATE INDEX accepted_intakes_proposal ON health.accepted_intakes (document_id, revision, subject_key);
CREATE INDEX accepted_intakes_source_file ON health.accepted_intakes (source_file_id, subject_key);
CREATE INDEX accepted_intakes_decision ON health.accepted_intakes (decision_id, subject_key);

-- Prescribed drug lines from an accepted document. indication_source says whether the
-- indication is written in the document or only reported by the patient.
CREATE TABLE health.medication_orders (
    id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    document_id       UUID NOT NULL,
    subject_key       TEXT NOT NULL,
    drug_name         TEXT NOT NULL CHECK (length(drug_name) <= 500),
    strength          TEXT CHECK (length(strength) <= 500),
    formulation       TEXT CHECK (length(formulation) <= 500),
    dose              TEXT CHECK (length(dose) <= 500),
    route             TEXT CHECK (length(route) <= 500),
    schedule_text     TEXT CHECK (length(schedule_text) <= 2000),
    start_date        DATE,
    end_date          DATE,
    indication_text   TEXT CHECK (length(indication_text) <= 2000),
    indication_source TEXT NOT NULL CHECK (indication_source IN ('explicit_document', 'patient_reported', 'not_documented')),
    evidence          JSONB NOT NULL
                      CHECK (jsonb_typeof(evidence) = 'object' AND octet_length(evidence::text) <= 65536),
    FOREIGN KEY (document_id, subject_key) REFERENCES health.accepted_intakes (document_id, subject_key),
    CHECK (end_date IS NULL OR start_date IS NULL OR end_date >= start_date)
);
COMMENT ON TABLE health.medication_orders IS 'Prescribed drug lines from an accepted document';
CREATE INDEX medication_orders_document ON health.medication_orders (document_id, subject_key);

-- Pharmacy receipt header. currency_source records whether the currency was printed.
CREATE TABLE health.pharmacy_sales (
    document_id     UUID PRIMARY KEY,
    subject_key     TEXT NOT NULL,
    sale_date       DATE,
    pharmacy_name   TEXT CHECK (length(pharmacy_name) <= 500),
    currency        TEXT CHECK (currency ~ '^[A-Z]{3}$'),
    currency_source TEXT NOT NULL DEFAULT 'explicit_document'
                    CHECK (currency_source IN ('explicit_document', 'default_eur', 'ambiguous_symbol')),
    total_price     NUMERIC CHECK (total_price BETWEEN 0 AND 1000000),
    evidence        JSONB NOT NULL
                    CHECK (jsonb_typeof(evidence) = 'object' AND octet_length(evidence::text) <= 65536),
    UNIQUE (document_id, subject_key),
    FOREIGN KEY (document_id, subject_key) REFERENCES health.accepted_intakes (document_id, subject_key)
);
COMMENT ON TABLE health.pharmacy_sales IS 'Pharmacy receipt header from an accepted document';

-- Pharmacy receipt lines.
CREATE TABLE health.pharmacy_items (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    document_id  UUID NOT NULL,
    subject_key  TEXT NOT NULL,
    product_name TEXT NOT NULL CHECK (length(product_name) <= 500),
    quantity     NUMERIC CHECK (quantity > 0 AND quantity <= 10000),
    unit_price   NUMERIC CHECK (unit_price BETWEEN 0 AND 1000000),
    line_total   NUMERIC CHECK (line_total BETWEEN 0 AND 1000000),
    evidence     JSONB NOT NULL
                 CHECK (jsonb_typeof(evidence) = 'object' AND octet_length(evidence::text) <= 65536),
    FOREIGN KEY (document_id, subject_key) REFERENCES health.pharmacy_sales (document_id, subject_key)
);
COMMENT ON TABLE health.pharmacy_items IS 'Pharmacy receipt lines';
CREATE INDEX pharmacy_items_document ON health.pharmacy_items (document_id, subject_key);

-- Laboratory result lines exactly as written in an accepted document (not normalized;
-- assay mappings turn them into canonical metrics).
CREATE TABLE health.intake_laboratory_results (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    document_id     UUID NOT NULL,
    subject_key     TEXT NOT NULL,
    test_name       TEXT NOT NULL CHECK (length(test_name) <= 500),
    collection_date DATE,
    result_text     TEXT NOT NULL CHECK (length(result_text) <= 2000),
    unit            TEXT CHECK (length(unit) <= 200),
    reference_text  TEXT CHECK (length(reference_text) <= 2000),
    specimen        TEXT CHECK (length(specimen) <= 200),
    method          TEXT CHECK (length(method) <= 200),
    laboratory      TEXT CHECK (length(laboratory) <= 200),
    accession       TEXT CHECK (length(accession) <= 200),
    evidence        JSONB NOT NULL
                    CHECK (jsonb_typeof(evidence) = 'object' AND octet_length(evidence::text) <= 65536),
    UNIQUE (id, subject_key),
    FOREIGN KEY (document_id, subject_key) REFERENCES health.accepted_intakes (document_id, subject_key)
);
COMMENT ON TABLE health.intake_laboratory_results IS 'Lab result lines as written in an accepted document';
CREATE INDEX intake_laboratory_results_document ON health.intake_laboratory_results (document_id, subject_key);

-- Deletion receipt (tombstone). Rows are never physically deleted; reads exclude
-- documents that have a receipt. Written only by health.delete_filed_document().
CREATE TABLE health.document_deletions (
    document_id       UUID PRIMARY KEY,
    subject_key       TEXT NOT NULL,
    filed_document_id BIGINT NOT NULL UNIQUE,
    source_file_id    BIGINT NOT NULL UNIQUE,
    source_sha256     TEXT NOT NULL CHECK (source_sha256 ~ '^[a-f0-9]{64}$'),
    deleted_by        TEXT NOT NULL CHECK (length(deleted_by) BETWEEN 1 AND 320),
    reason            TEXT NOT NULL CHECK (length(btrim(reason)) BETWEEN 5 AND 500),
    deleted_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (document_id, subject_key) REFERENCES intake.documents (id, subject_key),
    FOREIGN KEY (filed_document_id, subject_key) REFERENCES health.documents (id, subject_key),
    FOREIGN KEY (source_file_id, subject_key) REFERENCES health.source_files (id, subject_key)
);
COMMENT ON TABLE health.document_deletions IS 'Deletion receipts (tombstones) for filed intake documents';
CREATE INDEX document_deletions_document ON health.document_deletions (document_id, subject_key);
CREATE INDEX document_deletions_filed ON health.document_deletions (filed_document_id, subject_key);
CREATE INDEX document_deletions_source ON health.document_deletions (source_file_id, subject_key);

-- Tombstone a filed intake document of one subject. Only a clinical, reviewed, intake/
-- file without raw records can be deleted, and only if the caller's snapshot (source
-- hash, filename, latest revision, proposal hash, accepted flag) still matches.
-- Idempotent: a second call for the same document returns true without a new receipt.
CREATE FUNCTION health.delete_filed_document(
    p_subject_key        TEXT,
    p_document_id        BIGINT,
    p_expected_source    TEXT,
    p_expected_revision  INTEGER,
    p_expected_proposal  TEXT,
    p_expected_accepted  BOOLEAN,
    p_confirmed_filename TEXT,
    p_actor              TEXT,
    p_reason             TEXT
) RETURNS BOOLEAN
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, health
AS $$
DECLARE v_target RECORD;
BEGIN
    IF p_subject_key IS NULL OR p_document_id IS NULL
       OR p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320
       OR p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 5 AND 500 THEN
        RAISE EXCEPTION 'invalid deletion request' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('clinical_filing'));

    SELECT document.id, document.source_file_id, source.sha256, source.path, source.evidence_domain,
           source.ingest_source, upload.id AS upload_id, upload.filename, proposal.revision,
           proposal.sha256 AS proposal_sha256,
           EXISTS (SELECT 1 FROM health.accepted_intakes a
                    WHERE a.document_id = upload.id AND a.subject_key = p_subject_key) AS accepted
      INTO v_target
      FROM health.documents document
      JOIN health.source_files source
        ON source.id = document.source_file_id AND source.subject_key = document.subject_key
      JOIN intake.documents upload
        ON upload.sha256 = source.sha256 AND upload.subject_key = document.subject_key
      LEFT JOIN LATERAL (SELECT p.revision, p.sha256 FROM intake.proposals p
                          WHERE p.document_id = upload.id ORDER BY p.revision DESC LIMIT 1) proposal ON true
     WHERE document.id = p_document_id AND document.subject_key = p_subject_key
       FOR UPDATE OF document, upload;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'only filed intake uploads can be deleted' USING ERRCODE = '22023';
    END IF;
    IF v_target.evidence_domain <> 'clinical' OR v_target.ingest_source <> 'reviewed_medical'
       OR v_target.path NOT LIKE 'intake/%'
       OR EXISTS (SELECT 1 FROM health.source_records WHERE source_file_id = v_target.source_file_id) THEN
        RAISE EXCEPTION 'shared or staged source is protected' USING ERRCODE = '22023';
    END IF;
    IF v_target.sha256 IS DISTINCT FROM p_expected_source
       OR v_target.filename IS DISTINCT FROM p_confirmed_filename
       OR v_target.revision IS DISTINCT FROM p_expected_revision
       OR v_target.proposal_sha256 IS DISTINCT FROM p_expected_proposal
       OR v_target.accepted IS DISTINCT FROM p_expected_accepted THEN
        RAISE EXCEPTION 'deletion snapshot changed' USING ERRCODE = '40001';
    END IF;

    INSERT INTO health.document_deletions
           (document_id, subject_key, filed_document_id, source_file_id, source_sha256, deleted_by, reason)
    VALUES (v_target.upload_id, p_subject_key, v_target.id, v_target.source_file_id, v_target.sha256,
            p_actor, btrim(p_reason))
    ON CONFLICT (document_id) DO NOTHING;
    RETURN true;
END
$$;

-- ---- Subject administration (admin web flows) --------------------------------------
-- Create a subject. It never becomes the default here; use set_default_subject().
CREATE FUNCTION health.create_subject(
    p_subject_key   TEXT,
    p_display_name  TEXT,
    p_home_timezone TEXT,
    p_actor         TEXT
) RETURNS health.subjects
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, health
AS $$
DECLARE v_row health.subjects;
BEGIN
    IF p_subject_key IS NULL OR p_subject_key !~ '^[a-z0-9][a-z0-9_-]{0,62}$'
       OR p_display_name IS NULL OR length(btrim(p_display_name)) NOT BETWEEN 1 AND 200
       OR NOT health.is_valid_timezone(COALESCE(p_home_timezone, 'UTC'))
       OR p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320 THEN
        RAISE EXCEPTION 'invalid subject' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('subjects'));
    INSERT INTO health.subjects (subject_key, display_name, is_default, home_timezone, created_by, updated_by)
    VALUES (p_subject_key, btrim(p_display_name), false, COALESCE(p_home_timezone, 'UTC'), p_actor, p_actor)
    RETURNING * INTO v_row;
    RETURN v_row;
END
$$;

-- Change display name and/or home timezone. NULL arguments leave a value unchanged.
CREATE FUNCTION health.update_subject(
    p_subject_key   TEXT,
    p_display_name  TEXT,
    p_home_timezone TEXT,
    p_actor         TEXT
) RETURNS health.subjects
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, health
AS $$
DECLARE v_row health.subjects;
BEGIN
    IF p_subject_key IS NULL
       OR (p_display_name IS NOT NULL AND length(btrim(p_display_name)) NOT BETWEEN 1 AND 200)
       OR (p_home_timezone IS NOT NULL AND NOT health.is_valid_timezone(p_home_timezone))
       OR p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320 THEN
        RAISE EXCEPTION 'invalid subject update' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('subjects'));
    UPDATE health.subjects s
       SET display_name  = COALESCE(btrim(p_display_name), s.display_name),
           home_timezone = COALESCE(p_home_timezone, s.home_timezone),
           updated_at    = now(),
           updated_by    = p_actor
     WHERE s.subject_key = p_subject_key
    RETURNING * INTO v_row;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'unknown subject' USING ERRCODE = '22023';
    END IF;
    RETURN v_row;
END
$$;

-- Make one subject the default; the previous default is cleared in the same transaction.
CREATE FUNCTION health.set_default_subject(p_subject_key TEXT, p_actor TEXT) RETURNS health.subjects
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, health
AS $$
DECLARE v_row health.subjects;
BEGIN
    IF p_subject_key IS NULL OR p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320 THEN
        RAISE EXCEPTION 'invalid default subject request' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('subjects'));
    IF NOT EXISTS (SELECT 1 FROM health.subjects WHERE subject_key = p_subject_key) THEN
        RAISE EXCEPTION 'unknown subject' USING ERRCODE = '22023';
    END IF;
    -- Two statements: the partial unique index is checked per row.
    UPDATE health.subjects SET is_default = false, updated_at = now(), updated_by = p_actor
     WHERE is_default AND subject_key <> p_subject_key;
    UPDATE health.subjects SET is_default = true, updated_at = now(), updated_by = p_actor
     WHERE subject_key = p_subject_key
    RETURNING * INTO v_row;
    RETURN v_row;
END
$$;


-- =====================================================================================
-- 5. assay: reviewed mappings (global definitions)
-- =====================================================================================
-- A mapping version proposes how a lab result line maps to a canonical metric, citing one
-- evidence result. A reviewer approves or rejects it; approved versions are applied to
-- individual results (which belong to a subject). Revocations undo either step.

CREATE TABLE assay.mapping_versions (
    mapping_id         UUID NOT NULL,
    version            INTEGER NOT NULL CHECK (version > 0),
    proposal_sha256    TEXT NOT NULL CHECK (proposal_sha256 ~ '^[a-f0-9]{64}$'),
    payload            JSONB NOT NULL
                       CHECK (jsonb_typeof(payload) = 'object' AND octet_length(payload::text) <= 20000),
    evidence_result_id BIGINT NOT NULL REFERENCES health.intake_laboratory_results (id),
    proposed_by        TEXT NOT NULL CHECK (length(proposed_by) BETWEEN 1 AND 320),
    proposed_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (mapping_id, version),
    UNIQUE (mapping_id, proposal_sha256),
    UNIQUE (mapping_id, version, proposal_sha256)
);
COMMENT ON TABLE assay.mapping_versions IS 'Proposed lab-result-to-metric mapping version citing an evidence result';
CREATE INDEX mapping_versions_evidence ON assay.mapping_versions (evidence_result_id);

CREATE TABLE assay.mapping_decisions (
    mapping_id      UUID NOT NULL,
    version         INTEGER NOT NULL,
    proposal_sha256 TEXT NOT NULL,
    decision        TEXT NOT NULL CHECK (decision IN ('approve', 'reject')),
    reviewer        TEXT NOT NULL CHECK (length(reviewer) BETWEEN 1 AND 320),
    reason          TEXT NOT NULL CHECK (length(btrim(reason)) BETWEEN 5 AND 2000),
    decided_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (mapping_id, version),
    FOREIGN KEY (mapping_id, version, proposal_sha256)
        REFERENCES assay.mapping_versions (mapping_id, version, proposal_sha256)
);
COMMENT ON TABLE assay.mapping_decisions IS 'approve/reject decision per mapping version';
CREATE INDEX mapping_decisions_version ON assay.mapping_decisions (mapping_id, version, proposal_sha256);

CREATE TABLE assay.mapping_revocations (
    mapping_id UUID NOT NULL,
    version    INTEGER NOT NULL,
    reviewer   TEXT NOT NULL CHECK (length(reviewer) BETWEEN 1 AND 320),
    reason     TEXT NOT NULL CHECK (length(btrim(reason)) BETWEEN 5 AND 2000),
    revoked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (mapping_id, version),
    FOREIGN KEY (mapping_id, version) REFERENCES assay.mapping_decisions (mapping_id, version)
);
COMMENT ON TABLE assay.mapping_revocations IS 'Revocation of an approved mapping version';

CREATE TABLE assay.result_applications (
    id              UUID PRIMARY KEY,
    result_id       BIGINT NOT NULL REFERENCES health.intake_laboratory_results (id),
    mapping_id      UUID NOT NULL,
    version         INTEGER NOT NULL,
    proposal_sha256 TEXT NOT NULL,
    result_sha256   TEXT NOT NULL CHECK (result_sha256 ~ '^[a-f0-9]{64}$'),
    reviewer        TEXT NOT NULL CHECK (length(reviewer) BETWEEN 1 AND 320),
    reason          TEXT NOT NULL CHECK (length(btrim(reason)) BETWEEN 5 AND 2000),
    applied_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (result_id, mapping_id, version),
    FOREIGN KEY (mapping_id, version) REFERENCES assay.mapping_decisions (mapping_id, version),
    FOREIGN KEY (mapping_id, version, proposal_sha256)
        REFERENCES assay.mapping_versions (mapping_id, version, proposal_sha256)
);
COMMENT ON TABLE assay.result_applications IS 'Application of an approved mapping to one lab result (bound to the result hash)';
CREATE INDEX result_applications_mapping ON assay.result_applications (mapping_id, version, proposal_sha256);

CREATE TABLE assay.application_revocations (
    application_id UUID PRIMARY KEY REFERENCES assay.result_applications (id),
    reviewer       TEXT NOT NULL CHECK (length(reviewer) BETWEEN 1 AND 320),
    reason         TEXT NOT NULL CHECK (length(btrim(reason)) BETWEEN 5 AND 2000),
    revoked_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
COMMENT ON TABLE assay.application_revocations IS 'Revocation of one result application';

-- Applications in force: approved, not revoked, and neither the result nor the mapping's
-- evidence result belongs to a deleted document. subject_key is the result's subject.
CREATE VIEW assay.active_applications AS
SELECT application.id, result.subject_key, application.result_id, application.mapping_id,
       application.version, application.proposal_sha256, application.result_sha256,
       application.reviewer, application.reason, application.applied_at,
       version.payload ->> 'canonical_metric'       AS canonical_metric,
       version.payload -> 'context'                 AS context,
       version.evidence_result_id                   AS mapping_evidence_result_id,
       version.payload ->> 'evidence_result_sha256' AS mapping_evidence_sha256
  FROM assay.result_applications application
  JOIN health.intake_laboratory_results result ON result.id = application.result_id
  JOIN assay.mapping_versions version
    ON version.mapping_id = application.mapping_id AND version.version = application.version
  JOIN assay.mapping_decisions decision
    ON decision.mapping_id = application.mapping_id AND decision.version = application.version
 WHERE decision.decision = 'approve'
   AND NOT EXISTS (SELECT 1 FROM assay.mapping_revocations r
                    WHERE r.mapping_id = application.mapping_id AND r.version = application.version)
   AND NOT EXISTS (SELECT 1 FROM assay.application_revocations r WHERE r.application_id = application.id)
   AND NOT EXISTS (SELECT 1 FROM health.intake_laboratory_results lr
                     JOIN health.document_deletions deleted ON deleted.document_id = lr.document_id
                    WHERE lr.id IN (application.result_id, version.evidence_result_id));
COMMENT ON VIEW assay.active_applications IS 'Approved, unrevoked mapping applications on undeleted results';


-- =====================================================================================
-- 6. profile: per-subject revisioned profile
-- =====================================================================================
-- All tables are append-only; the current value is the latest revision (height: latest
-- effective_date <= day, then latest revision). A NULL value clears the entry.
-- Writes go through the add_* functions, which use optimistic concurrency: the caller
-- passes the subject's current maximum revision for that table ("expected"); if another
-- write happened in between, the result is 'conflict' and nothing is written.
-- Result: ('invalid', NULL) | ('conflict', current_revision) | ('saved', new_revision).

CREATE TABLE profile.entries (
    revision       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    subject_key    TEXT NOT NULL REFERENCES health.subjects,
    kind           TEXT NOT NULL CHECK (kind IN ('birth_date', 'height')),
    birth_date     DATE,
    height_cm      NUMERIC(6, 2),
    effective_date DATE,
    recorded_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    recorded_by    TEXT NOT NULL CHECK (length(recorded_by) BETWEEN 1 AND 320),
    CHECK ((kind = 'birth_date' AND height_cm IS NULL AND effective_date IS NULL)
        OR (kind = 'height' AND birth_date IS NULL AND effective_date IS NOT NULL
            AND (height_cm IS NULL OR (height_cm > 0 AND height_cm <= 500))))
);
COMMENT ON TABLE profile.entries IS 'Birth date and height entries (append-only, revisioned per subject)';
CREATE INDEX entries_subject_revision ON profile.entries (subject_key, revision DESC);
CREATE INDEX entries_height_effective ON profile.entries (subject_key, effective_date DESC, revision DESC)
    WHERE kind = 'height';

CREATE TABLE profile.muscle_mass_entries (
    revision     BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    subject_key  TEXT NOT NULL REFERENCES health.subjects,
    measured_day DATE NOT NULL,
    mass_kg      NUMERIC(6, 2) CHECK (mass_kg IS NULL OR (mass_kg > 0 AND mass_kg <= 500)),
    recorded_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    recorded_by  TEXT NOT NULL CHECK (length(recorded_by) BETWEEN 1 AND 320)
);
COMMENT ON TABLE profile.muscle_mass_entries IS 'Manual muscle mass per day (append-only, revisioned per subject)';
CREATE INDEX muscle_mass_subject_revision ON profile.muscle_mass_entries (subject_key, revision DESC);
CREATE INDEX muscle_mass_day ON profile.muscle_mass_entries (subject_key, measured_day, revision DESC);

CREATE TABLE profile.activity_goal_entries (
    revision    BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    subject_key TEXT NOT NULL REFERENCES health.subjects,
    move_kcal   INTEGER NOT NULL CHECK (move_kcal BETWEEN 1 AND 10000),
    steps       INTEGER NOT NULL CHECK (steps BETWEEN 1 AND 100000),
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    recorded_by TEXT NOT NULL CHECK (length(recorded_by) BETWEEN 1 AND 320)
);
COMMENT ON TABLE profile.activity_goal_entries IS 'Daily move and step goals (append-only, revisioned per subject)';
CREATE INDEX activity_goal_subject_revision ON profile.activity_goal_entries (subject_key, revision DESC);

CREATE FUNCTION profile.add_entry(
    p_subject_key       TEXT,
    p_kind              TEXT,
    p_birth_date        DATE,
    p_height_cm         NUMERIC,
    p_effective_date    DATE,
    p_expected_revision BIGINT,
    p_actor             TEXT
) RETURNS TABLE (status TEXT, revision BIGINT)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, profile
AS $$
DECLARE v_current BIGINT;
BEGIN
    IF p_subject_key IS NULL OR NOT EXISTS (SELECT 1 FROM health.subjects s WHERE s.subject_key = p_subject_key)
       OR p_expected_revision IS NULL OR p_expected_revision < 0
       OR p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320
       OR p_kind IS NULL OR p_kind NOT IN ('birth_date', 'height')
       OR (p_kind = 'birth_date' AND (p_height_cm IS NOT NULL OR p_effective_date IS NOT NULL
           OR (p_birth_date IS NOT NULL AND (p_birth_date < DATE '1900-01-01' OR p_birth_date > CURRENT_DATE))))
       OR (p_kind = 'height' AND (p_birth_date IS NOT NULL OR p_effective_date IS NULL
           OR p_effective_date < DATE '1900-01-01' OR p_effective_date > CURRENT_DATE
           OR (p_height_cm IS NOT NULL AND (p_height_cm::text IN ('NaN', 'Infinity', '-Infinity')
               OR p_height_cm <= 0 OR p_height_cm > 500 OR scale(p_height_cm) > 2)))) THEN
        RETURN QUERY SELECT 'invalid'::TEXT, NULL::BIGINT;
        RETURN;
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('profile_entries'));
    SELECT COALESCE(max(e.revision), 0) INTO v_current FROM profile.entries e WHERE e.subject_key = p_subject_key;
    IF v_current <> p_expected_revision THEN
        RETURN QUERY SELECT 'conflict'::TEXT, v_current;
        RETURN;
    END IF;
    INSERT INTO profile.entries (subject_key, kind, birth_date, height_cm, effective_date, recorded_by)
    VALUES (p_subject_key, p_kind, p_birth_date, p_height_cm, p_effective_date, p_actor)
    RETURNING profile.entries.revision INTO v_current;
    RETURN QUERY SELECT 'saved'::TEXT, v_current;
END
$$;

CREATE FUNCTION profile.add_muscle_mass(
    p_subject_key       TEXT,
    p_measured_day      DATE,
    p_mass_kg           NUMERIC,
    p_expected_revision BIGINT,
    p_actor             TEXT
) RETURNS TABLE (status TEXT, revision BIGINT)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, profile
AS $$
DECLARE v_current BIGINT;
BEGIN
    IF p_subject_key IS NULL OR NOT EXISTS (SELECT 1 FROM health.subjects s WHERE s.subject_key = p_subject_key)
       OR p_measured_day IS NULL OR p_measured_day < DATE '1900-01-01' OR p_measured_day > CURRENT_DATE
       OR p_expected_revision IS NULL OR p_expected_revision < 0
       OR p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320
       OR (p_mass_kg IS NOT NULL AND (p_mass_kg::text IN ('NaN', 'Infinity', '-Infinity')
           OR p_mass_kg <= 0 OR p_mass_kg > 500 OR scale(p_mass_kg) > 2)) THEN
        RETURN QUERY SELECT 'invalid'::TEXT, NULL::BIGINT;
        RETURN;
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('profile_muscle_mass'));
    SELECT COALESCE(max(e.revision), 0) INTO v_current
      FROM profile.muscle_mass_entries e WHERE e.subject_key = p_subject_key;
    IF v_current <> p_expected_revision THEN
        RETURN QUERY SELECT 'conflict'::TEXT, v_current;
        RETURN;
    END IF;
    INSERT INTO profile.muscle_mass_entries (subject_key, measured_day, mass_kg, recorded_by)
    VALUES (p_subject_key, p_measured_day, p_mass_kg, p_actor)
    RETURNING profile.muscle_mass_entries.revision INTO v_current;
    RETURN QUERY SELECT 'saved'::TEXT, v_current;
END
$$;

CREATE FUNCTION profile.add_activity_goals(
    p_subject_key       TEXT,
    p_move_kcal         INTEGER,
    p_steps             INTEGER,
    p_expected_revision BIGINT,
    p_actor             TEXT
) RETURNS TABLE (status TEXT, revision BIGINT)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, profile
AS $$
DECLARE v_current BIGINT;
BEGIN
    IF p_subject_key IS NULL OR NOT EXISTS (SELECT 1 FROM health.subjects s WHERE s.subject_key = p_subject_key)
       OR p_move_kcal IS NULL OR p_move_kcal NOT BETWEEN 1 AND 10000
       OR p_steps IS NULL OR p_steps NOT BETWEEN 1 AND 100000
       OR p_expected_revision IS NULL OR p_expected_revision < 0
       OR p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320 THEN
        RETURN QUERY SELECT 'invalid'::TEXT, NULL::BIGINT;
        RETURN;
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('profile_activity_goals'));
    SELECT COALESCE(max(e.revision), 0) INTO v_current
      FROM profile.activity_goal_entries e WHERE e.subject_key = p_subject_key;
    IF v_current <> p_expected_revision THEN
        RETURN QUERY SELECT 'conflict'::TEXT, v_current;
        RETURN;
    END IF;
    INSERT INTO profile.activity_goal_entries (subject_key, move_kcal, steps, recorded_by)
    VALUES (p_subject_key, p_move_kcal, p_steps, p_actor)
    RETURNING profile.activity_goal_entries.revision INTO v_current;
    RETURN QUERY SELECT 'saved'::TEXT, v_current;
END
$$;


-- =====================================================================================
-- 7. wellbeing: derived daily stats and primary activity data
-- =====================================================================================
-- Shared rules (data-model.md §9.4, wellbeing.md §7):
--   * day is the local calendar day of the row (under utc_offset_minutes where stored).
--   * source_key (64-hex) identifies one series (device/source/unit tuple, method).
--   * utc_offset_minutes is the UTC offset used; offset_assumed = true when the subject's
--     home timezone was used because the device offset was missing or invalid.
--   * unit is the canonical metric unit; unit_basis = 'source' when the source confirmed
--     it, 'default' when the canonical unit was assumed.
--   * flags is a TEXT[] from a fixed vocabulary (wellbeing.valid_flags). Flags are hints;
--     they never hide data.
--
-- Derived (rebuilt by the stats refresh, never carried in bundles):
--   sleep_*, weight_*, bp_measurements, heart_rate_*.  method_version is in every PK, and
--   a refresh replaces all rows of its range whatever their method.
-- Primary (imported, carried in bundles, cannot be recomputed from observations):
--   activity_*, workout_heart_rate, *_imports.

CREATE FUNCTION wellbeing.valid_flags(p_flags TEXT[]) RETURNS BOOLEAN
    LANGUAGE sql IMMUTABLE
    SET search_path = pg_catalog
AS $$
    SELECT p_flags IS NOT NULL
       AND array_position(p_flags, NULL) IS NULL
       AND p_flags <@ ARRAY[
           -- derivation defaults and hints (wellbeing.md §7)
           'partial', 'overlap_resolved', 'tie_averaged', 'offset_assumed', 'split_at_midnight',
           'unit_defaulted',
           -- activity import quality flags (legacy quality_flags vocabulary)
           'conflicting_snapshots', 'missing_or_invalid_source_value',
           'source_merged_fields', 'source_merged_steps', 'source_merged_calorie'
       ]::TEXT[]
$$;
COMMENT ON FUNCTION wellbeing.valid_flags(TEXT[]) IS 'Flag vocabulary for wellbeing rows; extend in a new migration';

-- ---- Evidence validation triggers ----------------------------------------------------
-- Subject integrity is enforced by composite FKs. These triggers add domain integrity:
-- derived rows may only cite wellbeing evidence of the right metric.

-- Activity rows and links must cite a record whose file is wellbeing evidence.
CREATE FUNCTION wellbeing.validate_activity_evidence() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog
AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM health.source_records r
          JOIN health.source_files f ON f.id = r.source_file_id
         WHERE r.id = NEW.record_id AND r.subject_key = NEW.subject_key AND f.evidence_domain = 'wellbeing'
    ) THEN
        RAISE EXCEPTION 'activity evidence must be a wellbeing record of the same subject' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;

-- Sleep interval links: a stage link must cite sleep.stage, a session link sleep.session.
CREATE FUNCTION wellbeing.validate_sleep_interval_observation() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog
AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM health.observations o
         WHERE o.id = NEW.observation_id AND o.subject_key = NEW.subject_key
           AND o.evidence_domain = 'wellbeing'
           AND o.metric = CASE NEW.role WHEN 'stage' THEN 'sleep.stage' ELSE 'sleep.session' END
    ) THEN
        RAISE EXCEPTION 'invalid sleep evidence domain or metric' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;

-- Sleep intervals must lie inside their session and use the session's offset.
CREATE FUNCTION wellbeing.validate_sleep_interval() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog
AS $$
BEGIN
    IF NEW.session_ordinal IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM wellbeing.sleep_sessions s
         WHERE (s.subject_key, s.day, s.source_key, s.method_version, s.ordinal)
             = (NEW.subject_key, NEW.day, NEW.source_key, NEW.method_version, NEW.session_ordinal)
           AND NEW.start_at >= s.start_at AND NEW.end_at <= s.end_at
           AND NEW.utc_offset_minutes = s.utc_offset_minutes
    ) THEN
        RAISE EXCEPTION 'sleep interval is outside its session' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;

-- Sleep session links must cite a wellbeing sleep.session observation of the same
-- device/source that starts with the session and ends within it.
CREATE FUNCTION wellbeing.validate_sleep_session_observation() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog
AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM health.observations o
          JOIN wellbeing.sleep_sessions s
            ON (s.subject_key, s.day, s.source_key, s.method_version, s.ordinal)
             = (NEW.subject_key, NEW.day, NEW.source_key, NEW.method_version, NEW.ordinal)
          JOIN wellbeing.sleep_days d
            ON (d.subject_key, d.day, d.source_key, d.method_version)
             = (s.subject_key, s.day, s.source_key, s.method_version)
         WHERE o.id = NEW.observation_id AND o.subject_key = NEW.subject_key
           AND o.evidence_domain = 'wellbeing' AND o.metric = 'sleep.session'
           AND o.start_at = s.start_at AND o.end_at > o.start_at AND o.end_at <= s.end_at
           AND o.device_code = d.device_code AND o.source_code = d.source_code
    ) THEN
        RAISE EXCEPTION 'invalid sleep session evidence' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;

-- Weight rows and samples must cite wellbeing body_weight observations.
CREATE FUNCTION wellbeing.validate_weight_observation() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog
AS $$
BEGIN
    IF NEW.observation_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM health.observations o
         WHERE o.id = NEW.observation_id AND o.subject_key = NEW.subject_key
           AND o.evidence_domain = 'wellbeing' AND o.metric = 'body_weight'
    ) THEN
        RAISE EXCEPTION 'invalid weight evidence domain or metric' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;

-- BP pairs: systolic and diastolic from the same wellbeing record with matching values;
-- an optional pulse from the same record.
CREATE FUNCTION wellbeing.validate_bp_measurement() RETURNS trigger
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
    ) THEN
        RAISE EXCEPTION 'invalid paired BP evidence' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;

-- Heart-rate samples must cite a preferred, valid wellbeing heart_rate.dynamic observation
-- of the day's device/source and raw unit, at the sample instant and with the same value.
CREATE FUNCTION wellbeing.validate_heart_rate_sample() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog
AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM health.observations o
          JOIN wellbeing.heart_rate_days d
            ON (d.subject_key, d.day, d.source_key, d.method_version)
             = (NEW.subject_key, NEW.day, NEW.source_key, NEW.method_version)
         WHERE o.id = NEW.observation_id AND o.subject_key = NEW.subject_key
           AND o.evidence_domain = 'wellbeing' AND o.metric = 'heart_rate.dynamic'
           AND o.start_at = NEW.measured_at AND o.value_num = NEW.value_num
           AND o.device_code = d.device_code AND o.source_code = d.source_code
           AND o.raw_unit IS NOT DISTINCT FROM d.raw_unit
           AND o.is_preferred AND o.quality_status = 'valid'
    ) THEN
        RAISE EXCEPTION 'invalid heart-rate evidence' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;

-- Workout heart-rate tracks must cite one of the workout's evidence records.
CREATE FUNCTION wellbeing.validate_workout_heart_rate() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog
AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM wellbeing.activity_workout_evidence e
         WHERE (e.subject_key, e.source_key, e.workout_key, e.record_id)
             = (NEW.subject_key, NEW.source_key, NEW.workout_key, NEW.record_id)
    ) THEN
        RAISE EXCEPTION 'workout heart-rate record is not evidence of the workout' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;

-- ---- Sleep (derived) ----------------------------------------------------------------
-- Per-night totals per series. day = local wake day.
CREATE TABLE wellbeing.sleep_days (
    subject_key            TEXT NOT NULL REFERENCES health.subjects,
    day                    DATE NOT NULL,
    source_key             TEXT NOT NULL CHECK (source_key ~ '^[a-f0-9]{64}$'),
    method_version         TEXT NOT NULL CHECK (length(method_version) BETWEEN 1 AND 120),
    device_code            TEXT NOT NULL CHECK (length(device_code) BETWEEN 1 AND 200),
    source_code            TEXT NOT NULL CHECK (length(source_code) BETWEEN 1 AND 200),
    sleep_ms               BIGINT CHECK (sleep_ms >= 0),
    session_ms             BIGINT NOT NULL CHECK (session_ms >= 0),
    covered_ms             BIGINT NOT NULL CHECK (covered_ms >= 0),
    awake_ms               BIGINT NOT NULL CHECK (awake_ms >= 0),
    nap_ms                 BIGINT NOT NULL CHECK (nap_ms >= 0),
    unknown_ms             BIGINT NOT NULL CHECK (unknown_ms >= 0),
    session_count          INTEGER NOT NULL CHECK (session_count >= 0),
    conflict_count         INTEGER NOT NULL CHECK (conflict_count >= 0),
    awakening_count        INTEGER CHECK (awakening_count >= 0),
    boundary_variant_count INTEGER NOT NULL DEFAULT 0 CHECK (boundary_variant_count >= 0),
    flags                  TEXT[] NOT NULL DEFAULT '{}' CHECK (wellbeing.valid_flags(flags)),
    refreshed_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (subject_key, day, source_key, method_version),
    CHECK (covered_ms <= session_ms),
    CHECK (sleep_ms IS NULL OR sleep_ms <= covered_ms)
);
COMMENT ON TABLE wellbeing.sleep_days IS 'Derived: per-night sleep totals per series (day = local wake day)';
CREATE INDEX sleep_days_series ON wellbeing.sleep_days (subject_key, source_key, method_version, day);

-- Accepted recorded sessions of a night.
CREATE TABLE wellbeing.sleep_sessions (
    subject_key        TEXT NOT NULL,
    day                DATE NOT NULL,
    source_key         TEXT NOT NULL,
    method_version     TEXT NOT NULL,
    ordinal            INTEGER NOT NULL CHECK (ordinal >= 0),
    start_at           TIMESTAMPTZ NOT NULL,
    end_at             TIMESTAMPTZ NOT NULL,
    utc_offset_minutes INTEGER NOT NULL CHECK (utc_offset_minutes BETWEEN -840 AND 840),
    offset_assumed     BOOLEAN NOT NULL DEFAULT false,
    PRIMARY KEY (subject_key, day, source_key, method_version, ordinal),
    FOREIGN KEY (subject_key, day, source_key, method_version)
        REFERENCES wellbeing.sleep_days (subject_key, day, source_key, method_version) ON DELETE CASCADE,
    CHECK (end_at > start_at)
);
COMMENT ON TABLE wellbeing.sleep_sessions IS 'Derived: accepted sleep sessions of a night';

-- Stage intervals (deep/light/dream/awake/nap/unknown), optionally inside a session.
CREATE TABLE wellbeing.sleep_intervals (
    subject_key        TEXT NOT NULL,
    day                DATE NOT NULL,
    source_key         TEXT NOT NULL,
    method_version     TEXT NOT NULL,
    ordinal            INTEGER NOT NULL CHECK (ordinal >= 0),
    stage              TEXT NOT NULL CHECK (stage IN ('deep', 'light', 'dream', 'awake', 'nap', 'unknown')),
    start_at           TIMESTAMPTZ NOT NULL,
    end_at             TIMESTAMPTZ NOT NULL,
    utc_offset_minutes INTEGER NOT NULL CHECK (utc_offset_minutes BETWEEN -840 AND 840),
    offset_assumed     BOOLEAN NOT NULL DEFAULT false,
    session_ordinal    INTEGER CHECK (session_ordinal >= 0),
    flags              TEXT[] NOT NULL DEFAULT '{}' CHECK (wellbeing.valid_flags(flags)),
    PRIMARY KEY (subject_key, day, source_key, method_version, ordinal),
    FOREIGN KEY (subject_key, day, source_key, method_version)
        REFERENCES wellbeing.sleep_days (subject_key, day, source_key, method_version) ON DELETE CASCADE,
    FOREIGN KEY (subject_key, day, source_key, method_version, session_ordinal)
        REFERENCES wellbeing.sleep_sessions (subject_key, day, source_key, method_version, ordinal) ON DELETE CASCADE,
    CHECK (end_at > start_at)
);
COMMENT ON TABLE wellbeing.sleep_intervals IS 'Derived: sleep stage intervals of a night';
CREATE INDEX sleep_intervals_session
    ON wellbeing.sleep_intervals (subject_key, day, source_key, method_version, session_ordinal);

CREATE TRIGGER validate_sleep_interval BEFORE INSERT OR UPDATE ON wellbeing.sleep_intervals
    FOR EACH ROW EXECUTE FUNCTION wellbeing.validate_sleep_interval();

-- Evidence: session -> sleep.session observation(s).
CREATE TABLE wellbeing.sleep_session_observations (
    subject_key    TEXT NOT NULL,
    day            DATE NOT NULL,
    source_key     TEXT NOT NULL,
    method_version TEXT NOT NULL,
    ordinal        INTEGER NOT NULL,
    observation_id BIGINT NOT NULL,
    PRIMARY KEY (subject_key, day, source_key, method_version, ordinal, observation_id),
    FOREIGN KEY (subject_key, day, source_key, method_version, ordinal)
        REFERENCES wellbeing.sleep_sessions (subject_key, day, source_key, method_version, ordinal) ON DELETE CASCADE,
    FOREIGN KEY (observation_id, subject_key) REFERENCES health.observations (id, subject_key)
);
COMMENT ON TABLE wellbeing.sleep_session_observations IS 'Derived: session -> sleep.session observation evidence';
CREATE INDEX sleep_session_observations_observation
    ON wellbeing.sleep_session_observations (observation_id, subject_key);

CREATE TRIGGER validate_sleep_session_observation BEFORE INSERT OR UPDATE ON wellbeing.sleep_session_observations
    FOR EACH ROW EXECUTE FUNCTION wellbeing.validate_sleep_session_observation();

-- Evidence: interval -> sleep.stage (role 'stage') or sleep.session (role 'session').
CREATE TABLE wellbeing.sleep_interval_observations (
    subject_key    TEXT NOT NULL,
    day            DATE NOT NULL,
    source_key     TEXT NOT NULL,
    method_version TEXT NOT NULL,
    ordinal        INTEGER NOT NULL,
    role           TEXT NOT NULL CHECK (role IN ('stage', 'session')),
    observation_id BIGINT NOT NULL,
    PRIMARY KEY (subject_key, day, source_key, method_version, ordinal, role, observation_id),
    FOREIGN KEY (subject_key, day, source_key, method_version, ordinal)
        REFERENCES wellbeing.sleep_intervals (subject_key, day, source_key, method_version, ordinal) ON DELETE CASCADE,
    FOREIGN KEY (observation_id, subject_key) REFERENCES health.observations (id, subject_key)
);
COMMENT ON TABLE wellbeing.sleep_interval_observations IS 'Derived: interval -> stage/session observation evidence';
CREATE INDEX sleep_interval_observations_observation
    ON wellbeing.sleep_interval_observations (observation_id, subject_key);

CREATE TRIGGER validate_sleep_interval_observation BEFORE INSERT OR UPDATE ON wellbeing.sleep_interval_observations
    FOR EACH ROW EXECUTE FUNCTION wellbeing.validate_sleep_interval_observation();

-- ---- Weight (derived) ---------------------------------------------------------------
-- Latest weight per local day per series. Body weight is always kg; unit_basis says
-- whether the source confirmed kg or kg was assumed. If several different values share
-- the latest instant, their mean is stored, flag 'tie_averaged', observation_id NULL.
CREATE TABLE wellbeing.weight_days (
    subject_key    TEXT NOT NULL REFERENCES health.subjects,
    day            DATE NOT NULL,
    source_key     TEXT NOT NULL CHECK (source_key ~ '^[a-f0-9]{64}$'),
    method_version TEXT NOT NULL CHECK (length(method_version) BETWEEN 1 AND 120),
    device_code    TEXT NOT NULL CHECK (length(device_code) BETWEEN 1 AND 200),
    source_code    TEXT NOT NULL CHECK (length(source_code) BETWEEN 1 AND 200),
    source_type    TEXT CHECK (length(source_type) BETWEEN 1 AND 500),
    ingest_source  TEXT NOT NULL CHECK (ingest_source IN ('reviewed_medical', 'huawei_health_export')),
    raw_unit       TEXT CHECK (length(raw_unit) <= 100),
    unit           TEXT NOT NULL DEFAULT 'kg' CHECK (unit = 'kg'),
    unit_basis     TEXT NOT NULL CHECK (unit_basis IN ('source', 'default')),
    value_num      NUMERIC NOT NULL CHECK (value_num > 0),
    observation_id BIGINT,
    sample_count   INTEGER NOT NULL CHECK (sample_count > 0),
    flags          TEXT[] NOT NULL DEFAULT '{}' CHECK (wellbeing.valid_flags(flags)),
    refreshed_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (subject_key, day, source_key, method_version),
    FOREIGN KEY (observation_id, subject_key) REFERENCES health.observations (id, subject_key),
    CHECK ((observation_id IS NULL) = ('tie_averaged' = ANY (flags)))
);
COMMENT ON TABLE wellbeing.weight_days IS 'Derived: latest body weight (kg) per local day per series';
CREATE INDEX weight_days_series ON wellbeing.weight_days (subject_key, source_key, method_version, day);
CREATE INDEX weight_days_observation ON wellbeing.weight_days (observation_id, subject_key);

CREATE TRIGGER validate_weight_observation BEFORE INSERT OR UPDATE ON wellbeing.weight_days
    FOR EACH ROW EXECUTE FUNCTION wellbeing.validate_weight_observation();

-- All weight samples of a day (kg).
CREATE TABLE wellbeing.weight_samples (
    subject_key    TEXT NOT NULL,
    day            DATE NOT NULL,
    source_key     TEXT NOT NULL,
    method_version TEXT NOT NULL,
    observation_id BIGINT NOT NULL,
    measured_at    TIMESTAMPTZ NOT NULL,
    value_num      NUMERIC NOT NULL CHECK (value_num > 0),
    PRIMARY KEY (subject_key, day, source_key, method_version, observation_id),
    FOREIGN KEY (subject_key, day, source_key, method_version)
        REFERENCES wellbeing.weight_days (subject_key, day, source_key, method_version) ON DELETE CASCADE,
    FOREIGN KEY (observation_id, subject_key) REFERENCES health.observations (id, subject_key)
);
COMMENT ON TABLE wellbeing.weight_samples IS 'Derived: every weight sample of a day';
CREATE INDEX weight_samples_previous
    ON wellbeing.weight_samples (subject_key, source_key, method_version, measured_at DESC);
CREATE INDEX weight_samples_observation ON wellbeing.weight_samples (observation_id, subject_key);

CREATE TRIGGER validate_weight_sample BEFORE INSERT OR UPDATE ON wellbeing.weight_samples
    FOR EACH ROW EXECUTE FUNCTION wellbeing.validate_weight_observation();

-- ---- Blood pressure (derived) -------------------------------------------------------
-- One paired reading: systolic and diastolic from the same source record, optional pulse.
CREATE TABLE wellbeing.bp_measurements (
    subject_key        TEXT NOT NULL REFERENCES health.subjects,
    day                DATE NOT NULL,
    source_key         TEXT NOT NULL CHECK (source_key ~ '^[a-f0-9]{64}$'),
    method_version     TEXT NOT NULL CHECK (length(method_version) BETWEEN 1 AND 120),
    pair_key           TEXT NOT NULL CHECK (pair_key ~ '^[a-f0-9]{64}$'),
    measured_at        TIMESTAMPTZ NOT NULL,
    utc_offset_minutes INTEGER NOT NULL CHECK (utc_offset_minutes BETWEEN -840 AND 840),
    offset_assumed     BOOLEAN NOT NULL DEFAULT false,
    device_code        TEXT NOT NULL CHECK (length(device_code) BETWEEN 1 AND 200),
    source_code        TEXT NOT NULL CHECK (length(source_code) BETWEEN 1 AND 200),
    ingest_source      TEXT NOT NULL CHECK (ingest_source IN ('reviewed_medical', 'huawei_health_export')),
    source_type        TEXT NOT NULL CHECK (length(source_type) BETWEEN 1 AND 500),
    unit               TEXT NOT NULL DEFAULT 'mmHg' CHECK (unit = 'mmHg'),
    systolic           NUMERIC NOT NULL CHECK (systolic > 0),
    diastolic          NUMERIC NOT NULL,
    systolic_id        BIGINT NOT NULL,
    diastolic_id       BIGINT NOT NULL,
    systolic_raw_unit  TEXT CHECK (length(systolic_raw_unit) <= 100),
    diastolic_raw_unit TEXT CHECK (length(diastolic_raw_unit) <= 100),
    systolic_basis     TEXT NOT NULL CHECK (systolic_basis IN ('source', 'default')),
    diastolic_basis    TEXT NOT NULL CHECK (diastolic_basis IN ('source', 'default')),
    systolic_origin    TEXT NOT NULL
                       CHECK (systolic_origin IN ('clinical', 'estimated', 'unknown', 'manual', 'device', 'patient_reported')),
    diastolic_origin   TEXT NOT NULL
                       CHECK (diastolic_origin IN ('clinical', 'estimated', 'unknown', 'manual', 'device', 'patient_reported')),
    pulse_id           BIGINT,
    pulse_metric       TEXT CHECK (pulse_metric IN ('ecg.mean_heart_rate', 'heart_rate.resting', 'heart_rate.dynamic')),
    pulse_value        NUMERIC CHECK (pulse_value > 0),
    pulse_unit         TEXT CHECK (pulse_unit = 'bpm'),
    pulse_raw_unit     TEXT CHECK (length(pulse_raw_unit) <= 100),
    pulse_basis        TEXT CHECK (pulse_basis IN ('source', 'default')),
    flags              TEXT[] NOT NULL DEFAULT '{}' CHECK (wellbeing.valid_flags(flags)),
    refreshed_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (subject_key, day, source_key, method_version, pair_key),
    FOREIGN KEY (systolic_id, subject_key) REFERENCES health.observations (id, subject_key),
    FOREIGN KEY (diastolic_id, subject_key) REFERENCES health.observations (id, subject_key),
    FOREIGN KEY (pulse_id, subject_key) REFERENCES health.observations (id, subject_key),
    CHECK (diastolic > 0 AND diastolic < systolic),
    CHECK ((pulse_id IS NULL AND pulse_metric IS NULL AND pulse_value IS NULL AND pulse_unit IS NULL
            AND pulse_raw_unit IS NULL AND pulse_basis IS NULL)
        OR (pulse_id IS NOT NULL AND pulse_metric IS NOT NULL AND pulse_value IS NOT NULL
            AND pulse_unit IS NOT NULL AND pulse_basis IS NOT NULL))
);
COMMENT ON TABLE wellbeing.bp_measurements IS 'Derived: paired systolic/diastolic readings (mmHg) with optional pulse';
CREATE INDEX bp_series ON wellbeing.bp_measurements (subject_key, source_key, method_version, day);
CREATE INDEX bp_source_time ON wellbeing.bp_measurements (subject_key, source_key, method_version, measured_at DESC);
CREATE INDEX bp_systolic_history ON wellbeing.bp_measurements (subject_key, source_key, method_version, systolic);
CREATE INDEX bp_diastolic_history ON wellbeing.bp_measurements (subject_key, source_key, method_version, diastolic);
CREATE INDEX bp_systolic_observation ON wellbeing.bp_measurements (systolic_id, subject_key);
CREATE INDEX bp_diastolic_observation ON wellbeing.bp_measurements (diastolic_id, subject_key);
CREATE INDEX bp_pulse_observation ON wellbeing.bp_measurements (pulse_id, subject_key);

CREATE TRIGGER validate_bp_measurement BEFORE INSERT OR UPDATE ON wellbeing.bp_measurements
    FOR EACH ROW EXECUTE FUNCTION wellbeing.validate_bp_measurement();

-- ---- Heart rate (derived) -----------------------------------------------------------
-- Daily min/max/sum/count per series; mean = value_sum / sample_count at read time.
CREATE TABLE wellbeing.heart_rate_days (
    subject_key    TEXT NOT NULL REFERENCES health.subjects,
    day            DATE NOT NULL,
    source_key     TEXT NOT NULL CHECK (source_key ~ '^[a-f0-9]{64}$'),
    method_version TEXT NOT NULL CHECK (length(method_version) BETWEEN 1 AND 120),
    device_code    TEXT NOT NULL CHECK (length(device_code) BETWEEN 1 AND 200),
    source_code    TEXT NOT NULL CHECK (length(source_code) BETWEEN 1 AND 200),
    raw_unit       TEXT CHECK (length(raw_unit) <= 100),
    unit           TEXT NOT NULL DEFAULT 'bpm' CHECK (unit = 'bpm'),
    unit_basis     TEXT NOT NULL CHECK (unit_basis IN ('source', 'default')),
    minimum        NUMERIC NOT NULL,
    maximum        NUMERIC NOT NULL,
    value_sum      NUMERIC NOT NULL,
    sample_count   INTEGER NOT NULL CHECK (sample_count > 0),
    excluded_count INTEGER NOT NULL CHECK (excluded_count >= 0),
    flags          TEXT[] NOT NULL DEFAULT '{}' CHECK (wellbeing.valid_flags(flags)),
    refreshed_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (subject_key, day, source_key, method_version),
    CHECK (minimum > 0 AND maximum >= minimum AND value_sum > 0)
);
COMMENT ON TABLE wellbeing.heart_rate_days IS 'Derived: daily heart-rate aggregates (bpm) per series';
CREATE INDEX heart_rate_days_series ON wellbeing.heart_rate_days (subject_key, source_key, method_version, day);

-- Samples that went into a day, with their value (avoids a join to observations).
CREATE TABLE wellbeing.heart_rate_samples (
    subject_key    TEXT NOT NULL,
    day            DATE NOT NULL,
    source_key     TEXT NOT NULL,
    method_version TEXT NOT NULL,
    measured_at    TIMESTAMPTZ NOT NULL,
    observation_id BIGINT NOT NULL,
    value_num      NUMERIC NOT NULL CHECK (value_num > 0),
    PRIMARY KEY (subject_key, day, source_key, method_version, measured_at),
    FOREIGN KEY (subject_key, day, source_key, method_version)
        REFERENCES wellbeing.heart_rate_days (subject_key, day, source_key, method_version) ON DELETE CASCADE,
    FOREIGN KEY (observation_id, subject_key) REFERENCES health.observations (id, subject_key)
);
COMMENT ON TABLE wellbeing.heart_rate_samples IS 'Derived: heart-rate samples of a day';
CREATE INDEX heart_rate_samples_observation ON wellbeing.heart_rate_samples (observation_id, subject_key);

CREATE TRIGGER validate_heart_rate_sample BEFORE INSERT OR UPDATE ON wellbeing.heart_rate_samples
    FOR EACH ROW EXECUTE FUNCTION wellbeing.validate_heart_rate_sample();

-- ---- Activity (primary, carried in bundles) -----------------------------------------
-- One activity series (device + source + import method). method_version is the import
-- method that produced the series' day rings and workouts.
CREATE TABLE wellbeing.activity_sources (
    subject_key    TEXT NOT NULL REFERENCES health.subjects,
    source_key     TEXT NOT NULL CHECK (source_key ~ '^[a-f0-9]{64}$'),
    device_code    TEXT NOT NULL CHECK (length(device_code) BETWEEN 1 AND 200),
    source_code    TEXT NOT NULL CHECK (length(source_code) BETWEEN 1 AND 200),
    method_version TEXT NOT NULL CHECK (length(method_version) BETWEEN 1 AND 120),
    unit_basis     TEXT NOT NULL CHECK (unit_basis IN ('source', 'default')),
    PRIMARY KEY (subject_key, source_key)
);
COMMENT ON TABLE wellbeing.activity_sources IS 'Primary: activity series (device/source/method) and its unit basis';

-- Daily ring values: move (kcal), exercise (min), steps (count). value_num is NULL with
-- an unavailable_reason when the source disagreed or had no value.
CREATE TABLE wellbeing.activity_days (
    subject_key        TEXT NOT NULL,
    source_key         TEXT NOT NULL,
    day                DATE NOT NULL,
    metric             TEXT NOT NULL CHECK (metric IN ('move', 'exercise', 'steps')),
    unit               TEXT NOT NULL,
    value_num          NUMERIC CHECK (value_num BETWEEN 0 AND 1000000000000),
    unavailable_reason TEXT CHECK (length(unavailable_reason) BETWEEN 1 AND 500),
    flags              TEXT[] NOT NULL DEFAULT '{}' CHECK (wellbeing.valid_flags(flags)),
    refreshed_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (subject_key, source_key, day, metric),
    FOREIGN KEY (subject_key, source_key)
        REFERENCES wellbeing.activity_sources (subject_key, source_key) ON DELETE CASCADE,
    CHECK ((metric, unit) IN (('move', 'kcal'), ('exercise', 'min'), ('steps', 'count'))),
    CHECK (metric <> 'steps' OR value_num = trunc(value_num)),
    CHECK (value_num IS NOT NULL OR unavailable_reason IS NOT NULL)
);
COMMENT ON TABLE wellbeing.activity_days IS 'Primary: daily move/exercise/steps per activity series';
CREATE INDEX activity_days_range ON wellbeing.activity_days (subject_key, day, metric, source_key);

CREATE TABLE wellbeing.activity_day_evidence (
    subject_key TEXT NOT NULL,
    source_key  TEXT NOT NULL,
    day         DATE NOT NULL,
    metric      TEXT NOT NULL,
    record_id   BIGINT NOT NULL,
    PRIMARY KEY (subject_key, source_key, day, metric, record_id),
    FOREIGN KEY (subject_key, source_key, day, metric)
        REFERENCES wellbeing.activity_days (subject_key, source_key, day, metric) ON DELETE CASCADE,
    FOREIGN KEY (record_id, subject_key) REFERENCES health.source_records (id, subject_key)
);
COMMENT ON TABLE wellbeing.activity_day_evidence IS 'Primary: activity day -> source record evidence';
CREATE INDEX activity_day_evidence_record ON wellbeing.activity_day_evidence (record_id, subject_key);

CREATE TRIGGER validate_activity_day_evidence BEFORE INSERT OR UPDATE ON wellbeing.activity_day_evidence
    FOR EACH ROW EXECUTE FUNCTION wellbeing.validate_activity_evidence();

-- Hourly values for one local day, from a separate hourly import method. The local start
-- is aligned to the hour and falls on day.
CREATE TABLE wellbeing.activity_hours (
    subject_key        TEXT NOT NULL,
    source_key         TEXT NOT NULL,
    method_version     TEXT NOT NULL CHECK (length(method_version) BETWEEN 1 AND 120),
    day                DATE NOT NULL,
    metric             TEXT NOT NULL CHECK (metric IN ('move', 'exercise', 'steps')),
    start_at           TIMESTAMPTZ NOT NULL,
    end_at             TIMESTAMPTZ NOT NULL,
    utc_offset_minutes INTEGER NOT NULL CHECK (utc_offset_minutes BETWEEN -840 AND 840),
    offset_assumed     BOOLEAN NOT NULL DEFAULT false,
    unit               TEXT NOT NULL,
    value_num          NUMERIC NOT NULL CHECK (value_num BETWEEN 0 AND 1000000000000),
    record_id          BIGINT NOT NULL,
    flags              TEXT[] NOT NULL DEFAULT '{}' CHECK (wellbeing.valid_flags(flags)),
    PRIMARY KEY (subject_key, source_key, method_version, day, metric, start_at),
    FOREIGN KEY (subject_key, source_key)
        REFERENCES wellbeing.activity_sources (subject_key, source_key) ON DELETE CASCADE,
    FOREIGN KEY (record_id, subject_key) REFERENCES health.source_records (id, subject_key),
    CHECK ((metric, unit) IN (('move', 'kcal'), ('exercise', 'min'), ('steps', 'count'))),
    CHECK (metric <> 'steps' OR value_num = trunc(value_num)),
    CHECK (end_at > start_at AND end_at <= start_at + interval '1 hour'),
    CHECK (((start_at AT TIME ZONE 'UTC') + utc_offset_minutes * interval '1 minute')::date = day),
    CHECK (date_trunc('hour', (start_at AT TIME ZONE 'UTC') + utc_offset_minutes * interval '1 minute')
           = (start_at AT TIME ZONE 'UTC') + utc_offset_minutes * interval '1 minute')
);
COMMENT ON TABLE wellbeing.activity_hours IS 'Primary: hourly move/exercise/steps per activity series';
CREATE INDEX activity_hours_record ON wellbeing.activity_hours (record_id, subject_key);

CREATE TRIGGER validate_activity_hour_record BEFORE INSERT OR UPDATE ON wellbeing.activity_hours
    FOR EACH ROW EXECUTE FUNCTION wellbeing.validate_activity_evidence();

CREATE TABLE wellbeing.activity_hour_evidence (
    subject_key    TEXT NOT NULL,
    source_key     TEXT NOT NULL,
    method_version TEXT NOT NULL,
    day            DATE NOT NULL,
    metric         TEXT NOT NULL,
    start_at       TIMESTAMPTZ NOT NULL,
    record_id      BIGINT NOT NULL,
    PRIMARY KEY (subject_key, source_key, method_version, day, metric, start_at, record_id),
    FOREIGN KEY (subject_key, source_key, method_version, day, metric, start_at)
        REFERENCES wellbeing.activity_hours (subject_key, source_key, method_version, day, metric, start_at)
        ON DELETE CASCADE,
    FOREIGN KEY (record_id, subject_key) REFERENCES health.source_records (id, subject_key)
);
COMMENT ON TABLE wellbeing.activity_hour_evidence IS 'Primary: activity hour -> source record evidence';
CREATE INDEX activity_hour_evidence_record ON wellbeing.activity_hour_evidence (record_id, subject_key);

CREATE TRIGGER validate_activity_hour_evidence BEFORE INSERT OR UPDATE ON wellbeing.activity_hour_evidence
    FOR EACH ROW EXECUTE FUNCTION wellbeing.validate_activity_evidence();

-- One workout. raw_values keeps the source summary verbatim (with source units).
CREATE TABLE wellbeing.activity_workouts (
    subject_key        TEXT NOT NULL,
    source_key         TEXT NOT NULL,
    workout_key        TEXT NOT NULL CHECK (workout_key ~ '^[a-f0-9]{64}$'),
    day                DATE NOT NULL,
    start_at           TIMESTAMPTZ NOT NULL,
    end_at             TIMESTAMPTZ NOT NULL,
    utc_offset_minutes INTEGER NOT NULL CHECK (utc_offset_minutes BETWEEN -840 AND 840),
    offset_assumed     BOOLEAN NOT NULL DEFAULT false,
    activity           TEXT NOT NULL
                       CHECK (activity IN ('walking', 'running', 'cycling', 'swimming', 'rowing', 'other', 'unclassified')),
    duration_ms        BIGINT CHECK (duration_ms >= 0),
    calories_kcal      NUMERIC CHECK (calories_kcal BETWEEN 0 AND 1000000000000),
    steps              BIGINT CHECK (steps >= 0),
    distance_m         NUMERIC CHECK (distance_m BETWEEN 0 AND 1000000000000),
    average_pulse      NUMERIC CHECK (average_pulse > 0 AND average_pulse <= 1000),
    raw_values         JSONB NOT NULL
                       CHECK (jsonb_typeof(raw_values) = 'object' AND octet_length(raw_values::text) <= 65536),
    record_id          BIGINT NOT NULL,
    flags              TEXT[] NOT NULL DEFAULT '{}' CHECK (wellbeing.valid_flags(flags)),
    PRIMARY KEY (subject_key, source_key, workout_key),
    FOREIGN KEY (subject_key, source_key)
        REFERENCES wellbeing.activity_sources (subject_key, source_key) ON DELETE CASCADE,
    FOREIGN KEY (record_id, subject_key) REFERENCES health.source_records (id, subject_key),
    CHECK (end_at >= start_at),
    CHECK (((start_at AT TIME ZONE 'UTC') + utc_offset_minutes * interval '1 minute')::date = day)
);
COMMENT ON TABLE wellbeing.activity_workouts IS 'Primary: workouts with summary values and raw source values';
CREATE INDEX activity_workouts_range ON wellbeing.activity_workouts (subject_key, source_key, day, workout_key);
CREATE INDEX activity_workouts_record ON wellbeing.activity_workouts (record_id, subject_key);

CREATE TRIGGER validate_activity_workout_record BEFORE INSERT OR UPDATE ON wellbeing.activity_workouts
    FOR EACH ROW EXECUTE FUNCTION wellbeing.validate_activity_evidence();

CREATE TABLE wellbeing.activity_workout_evidence (
    subject_key TEXT NOT NULL,
    source_key  TEXT NOT NULL,
    workout_key TEXT NOT NULL,
    record_id   BIGINT NOT NULL,
    PRIMARY KEY (subject_key, source_key, workout_key, record_id),
    FOREIGN KEY (subject_key, source_key, workout_key)
        REFERENCES wellbeing.activity_workouts (subject_key, source_key, workout_key) ON DELETE CASCADE,
    FOREIGN KEY (record_id, subject_key) REFERENCES health.source_records (id, subject_key)
);
COMMENT ON TABLE wellbeing.activity_workout_evidence IS 'Primary: workout -> source record evidence';
CREATE INDEX activity_workout_evidence_record ON wellbeing.activity_workout_evidence (record_id, subject_key);

CREATE TRIGGER validate_activity_workout_evidence BEFORE INSERT OR UPDATE ON wellbeing.activity_workout_evidence
    FOR EACH ROW EXECUTE FUNCTION wellbeing.validate_activity_evidence();

-- Per-workout heart-rate curve (source lines verbatim plus parsed samples).
CREATE TABLE wellbeing.workout_heart_rate (
    subject_key    TEXT NOT NULL,
    source_key     TEXT NOT NULL,
    workout_key    TEXT NOT NULL,
    method_version TEXT NOT NULL CHECK (length(method_version) BETWEEN 1 AND 120),
    record_id      BIGINT NOT NULL,
    source_lines   JSONB NOT NULL
                   CHECK (jsonb_typeof(source_lines) = 'array' AND octet_length(source_lines::text) <= 1048576),
    samples        JSONB NOT NULL
                   CHECK (jsonb_typeof(samples) = 'array' AND octet_length(samples::text) <= 1048576),
    excluded_count INTEGER NOT NULL CHECK (excluded_count >= 0),
    PRIMARY KEY (subject_key, source_key, workout_key, method_version),
    FOREIGN KEY (subject_key, source_key, workout_key)
        REFERENCES wellbeing.activity_workouts (subject_key, source_key, workout_key) ON DELETE CASCADE,
    FOREIGN KEY (record_id, subject_key) REFERENCES health.source_records (id, subject_key)
);
COMMENT ON TABLE wellbeing.workout_heart_rate IS 'Primary: per-workout heart-rate curve';
CREATE INDEX workout_heart_rate_record ON wellbeing.workout_heart_rate (record_id, subject_key);

CREATE TRIGGER validate_workout_heart_rate BEFORE INSERT OR UPDATE ON wellbeing.workout_heart_rate
    FOR EACH ROW EXECUTE FUNCTION wellbeing.validate_workout_heart_rate();

-- One row per imported activity bundle (fingerprint and counts).
CREATE TABLE wellbeing.activity_imports (
    subject_key    TEXT NOT NULL REFERENCES health.subjects,
    bundle_sha256  TEXT NOT NULL CHECK (bundle_sha256 ~ '^[a-f0-9]{64}$'),
    method_version TEXT NOT NULL CHECK (length(method_version) BETWEEN 1 AND 120),
    imported_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    counts         JSONB NOT NULL CHECK (jsonb_typeof(counts) = 'object' AND octet_length(counts::text) <= 16384),
    PRIMARY KEY (subject_key, bundle_sha256)
);
COMMENT ON TABLE wellbeing.activity_imports IS 'Primary: imported activity day/workout bundles';

CREATE TABLE wellbeing.activity_hour_imports (
    subject_key    TEXT NOT NULL REFERENCES health.subjects,
    bundle_sha256  TEXT NOT NULL CHECK (bundle_sha256 ~ '^[a-f0-9]{64}$'),
    method_version TEXT NOT NULL CHECK (length(method_version) BETWEEN 1 AND 120),
    imported_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    counts         JSONB NOT NULL CHECK (jsonb_typeof(counts) = 'object' AND octet_length(counts::text) <= 16384),
    PRIMARY KEY (subject_key, bundle_sha256)
);
COMMENT ON TABLE wellbeing.activity_hour_imports IS 'Primary: imported hourly activity bundles';

CREATE TABLE wellbeing.workout_heart_rate_imports (
    subject_key   TEXT NOT NULL REFERENCES health.subjects,
    bundle_sha256 TEXT NOT NULL CHECK (bundle_sha256 ~ '^[a-f0-9]{64}$'),
    imported_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    counts        JSONB NOT NULL CHECK (jsonb_typeof(counts) = 'object' AND octet_length(counts::text) <= 16384),
    PRIMARY KEY (subject_key, bundle_sha256)
);
COMMENT ON TABLE wellbeing.workout_heart_rate_imports IS 'Primary: imported workout heart-rate bundles';


-- =====================================================================================
-- 8. access: web principals
-- =====================================================================================
-- Who may use the web app. The backend maps the verified identity (auth_method +
-- lower-case email) to a role and a subject. admin has subject_key NULL (all subjects);
-- user and reader are bound to one subject. Rows are never deleted; disable instead.
-- The local administrator is not stored here (always admin).

CREATE TABLE access.principals (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    auth_method TEXT NOT NULL CHECK (auth_method IN ('google')),
    identity    TEXT NOT NULL CHECK (length(identity) BETWEEN 3 AND 254 AND identity = lower(btrim(identity))
                                     AND identity ~ '^[^@[:space:]]+@[^@[:space:]]+$'),
    role        TEXT NOT NULL CHECK (role IN ('admin', 'user', 'reader')),
    subject_key TEXT REFERENCES health.subjects,
    enabled     BOOLEAN NOT NULL DEFAULT true,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_by  TEXT NOT NULL CHECK (length(created_by) BETWEEN 1 AND 320),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by  TEXT NOT NULL CHECK (length(updated_by) BETWEEN 1 AND 320),
    UNIQUE (auth_method, identity),
    CHECK ((role = 'admin') = (subject_key IS NULL))
);
COMMENT ON TABLE access.principals IS 'Web identities with role and subject (admin: all subjects)';
CREATE INDEX principals_subject ON access.principals (subject_key);

-- Append-only audit: one row per create/update with the resulting state.
CREATE TABLE access.principal_events (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    principal_id BIGINT NOT NULL REFERENCES access.principals,
    event        TEXT NOT NULL CHECK (event IN ('created', 'updated')),
    role         TEXT NOT NULL CHECK (role IN ('admin', 'user', 'reader')),
    subject_key  TEXT,
    enabled      BOOLEAN NOT NULL,
    actor        TEXT NOT NULL CHECK (length(actor) BETWEEN 1 AND 320),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
COMMENT ON TABLE access.principal_events IS 'Append-only audit of principal changes';
CREATE INDEX principal_events_principal ON access.principal_events (principal_id, id);

CREATE FUNCTION access.create_principal(
    p_auth_method TEXT,
    p_identity    TEXT,
    p_role        TEXT,
    p_subject_key TEXT,
    p_actor       TEXT
) RETURNS access.principals
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, access
AS $$
DECLARE
    v_identity TEXT := lower(btrim(p_identity));
    v_row      access.principals;
BEGIN
    IF p_auth_method IS NULL OR p_auth_method NOT IN ('google')
       OR v_identity IS NULL OR length(v_identity) NOT BETWEEN 3 AND 254
       OR v_identity !~ '^[^@[:space:]]+@[^@[:space:]]+$'
       OR p_role IS NULL OR p_role NOT IN ('admin', 'user', 'reader')
       OR (p_role = 'admin') <> (p_subject_key IS NULL)
       OR (p_subject_key IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM health.subjects s WHERE s.subject_key = p_subject_key))
       OR p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320 THEN
        RAISE EXCEPTION 'invalid principal' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('access_principals'));
    INSERT INTO access.principals (auth_method, identity, role, subject_key, created_by, updated_by)
    VALUES (p_auth_method, v_identity, p_role, p_subject_key, p_actor, p_actor)
    RETURNING * INTO v_row;
    INSERT INTO access.principal_events (principal_id, event, role, subject_key, enabled, actor)
    VALUES (v_row.id, 'created', v_row.role, v_row.subject_key, v_row.enabled, p_actor);
    RETURN v_row;
END
$$;

-- Replace role, subject and enabled flag of a principal (all three are required).
CREATE FUNCTION access.update_principal(
    p_id          BIGINT,
    p_role        TEXT,
    p_subject_key TEXT,
    p_enabled     BOOLEAN,
    p_actor       TEXT
) RETURNS access.principals
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, access
AS $$
DECLARE v_row access.principals;
BEGIN
    IF p_id IS NULL OR p_enabled IS NULL
       OR p_role IS NULL OR p_role NOT IN ('admin', 'user', 'reader')
       OR (p_role = 'admin') <> (p_subject_key IS NULL)
       OR (p_subject_key IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM health.subjects s WHERE s.subject_key = p_subject_key))
       OR p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320 THEN
        RAISE EXCEPTION 'invalid principal update' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('access_principals'));
    UPDATE access.principals p
       SET role = p_role, subject_key = p_subject_key, enabled = p_enabled,
           updated_at = now(), updated_by = p_actor
     WHERE p.id = p_id
    RETURNING * INTO v_row;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'unknown principal' USING ERRCODE = '22023';
    END IF;
    INSERT INTO access.principal_events (principal_id, event, role, subject_key, enabled, actor)
    VALUES (v_row.id, 'updated', v_row.role, v_row.subject_key, v_row.enabled, p_actor);
    RETURN v_row;
END
$$;


-- =====================================================================================
-- 9. ops: job queue
-- =====================================================================================
-- Admins request allow-listed jobs; a single worker (health_stats_writer) runs them.
-- Kinds:
--   database_check     connectivity check            subject NULL, params {}
--   validate_clinical  re-run clinical validation    subject optional, params {}
--   import_clinical    clinical import + validation  subject optional, params {}
--   refresh_wellbeing  rebuild derived wellbeing     subject required,
--                      params {"metric": all|sleep|weight|blood_pressure|heart_rate,
--                              optional "start"/"end": "YYYY-MM-DD" (both or neither)}
-- State machine: queued -> running -> succeeded | failed;  queued -> cancelled.

CREATE TABLE ops.jobs (
    id           UUID PRIMARY KEY,
    kind         TEXT NOT NULL CHECK (kind IN ('database_check', 'validate_clinical', 'import_clinical', 'refresh_wellbeing')),
    subject_key  TEXT REFERENCES health.subjects,
    params       JSONB NOT NULL DEFAULT '{}'
                 CHECK (jsonb_typeof(params) = 'object' AND octet_length(params::text) <= 4096),
    state        TEXT NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')),
    requested_by TEXT NOT NULL CHECK (length(requested_by) BETWEEN 1 AND 320),
    reason       TEXT NOT NULL CHECK (length(btrim(reason)) BETWEEN 5 AND 500),
    requested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at   TIMESTAMPTZ,
    finished_at  TIMESTAMPTZ,
    error_code   TEXT CHECK (error_code IN ('operation_failed', 'worker_interrupted')),
    CHECK (error_code IS NULL OR state = 'failed')
);
COMMENT ON TABLE ops.jobs IS 'Operator job queue (allow-listed kinds; subject NULL = system job)';
CREATE INDEX jobs_queue ON ops.jobs (requested_at, id) WHERE state IN ('queued', 'running');
CREATE INDEX jobs_recent ON ops.jobs (requested_at DESC, id DESC);
CREATE INDEX jobs_subject ON ops.jobs (subject_key);

CREATE TABLE ops.job_events (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_id     UUID NOT NULL REFERENCES ops.jobs,
    event      TEXT NOT NULL CHECK (event IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')),
    actor      TEXT NOT NULL CHECK (length(actor) BETWEEN 1 AND 320),
    reason     TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 500),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
COMMENT ON TABLE ops.job_events IS 'Append-only audit of job transitions';
CREATE INDEX job_events_job ON ops.job_events (job_id, id);

-- Request a job. Idempotent by job id: repeating an identical request returns the
-- existing job; a different request with the same id is rejected. At most 4 jobs may be
-- queued or running.
CREATE FUNCTION ops.request_job(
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
           OR v_params ->> 'metric' NOT IN ('all', 'sleep', 'weight', 'blood_pressure', 'heart_rate')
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

-- Cancel a queued job (running jobs cannot be cancelled).
CREATE FUNCTION ops.cancel_job(p_job_id UUID, p_actor TEXT, p_reason TEXT) RETURNS ops.jobs
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, ops
AS $$
DECLARE v_row ops.jobs;
BEGIN
    IF p_job_id IS NULL OR p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320
       OR p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 5 AND 500 THEN
        RAISE EXCEPTION 'invalid cancellation' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('ops_queue'));
    UPDATE ops.jobs SET state = 'cancelled', finished_at = now()
     WHERE id = p_job_id AND state = 'queued'
    RETURNING * INTO v_row;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'only queued jobs can be cancelled' USING ERRCODE = '22023';
    END IF;
    INSERT INTO ops.job_events (job_id, event, actor, reason) VALUES (p_job_id, 'cancelled', p_actor, btrim(p_reason));
    RETURN v_row;
END
$$;

-- Worker functions (health_stats_writer). The worker holds the session-level advisory
-- lock ops.lock_id('ops_worker') for its whole run, so only one worker is active:
--   1. recover_interrupted_jobs()  marks jobs left 'running' by a crashed worker as failed
--   2. start_next_job()            claims the oldest queued job (or a given one); NULL if none
--   3. finish_job()                records succeeded / failed

CREATE FUNCTION ops.recover_interrupted_jobs(p_actor TEXT) RETURNS INTEGER
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, ops
AS $$
DECLARE v_count INTEGER;
BEGIN
    IF p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320 THEN
        RAISE EXCEPTION 'invalid worker actor' USING ERRCODE = '22023';
    END IF;
    WITH failed AS (
        UPDATE ops.jobs SET state = 'failed', finished_at = now(), error_code = 'worker_interrupted'
         WHERE state = 'running'
        RETURNING id
    ), logged AS (
        INSERT INTO ops.job_events (job_id, event, actor, reason)
        SELECT id, 'failed', p_actor, 'worker_interrupted; outcome requires operator review' FROM failed
        RETURNING 1
    )
    SELECT count(*) INTO v_count FROM logged;
    RETURN v_count;
END
$$;

CREATE FUNCTION ops.start_next_job(p_actor TEXT, p_job_id UUID DEFAULT NULL) RETURNS ops.jobs
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, ops
AS $$
DECLARE v_row ops.jobs;
BEGIN
    IF p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320 THEN
        RAISE EXCEPTION 'invalid worker actor' USING ERRCODE = '22023';
    END IF;
    SELECT * INTO v_row FROM ops.jobs
     WHERE state = 'queued' AND (p_job_id IS NULL OR id = p_job_id)
     ORDER BY requested_at, id
     LIMIT 1
       FOR UPDATE SKIP LOCKED;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    UPDATE ops.jobs SET state = 'running', started_at = now() WHERE id = v_row.id RETURNING * INTO v_row;
    INSERT INTO ops.job_events (job_id, event, actor, reason) VALUES (v_row.id, 'running', p_actor, 'job started');
    RETURN v_row;
END
$$;

CREATE FUNCTION ops.finish_job(p_job_id UUID, p_state TEXT, p_error_code TEXT, p_actor TEXT) RETURNS ops.jobs
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, ops
AS $$
DECLARE v_row ops.jobs;
BEGIN
    IF p_job_id IS NULL OR p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320
       OR p_state IS NULL OR p_state NOT IN ('succeeded', 'failed')
       OR (p_state = 'succeeded' AND p_error_code IS NOT NULL)
       OR (p_state = 'failed' AND (p_error_code IS NULL OR p_error_code NOT IN ('operation_failed', 'worker_interrupted'))) THEN
        RAISE EXCEPTION 'invalid job completion' USING ERRCODE = '22023';
    END IF;
    UPDATE ops.jobs SET state = p_state, finished_at = now(), error_code = p_error_code
     WHERE id = p_job_id AND state = 'running'
    RETURNING * INTO v_row;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'only running jobs can be finished' USING ERRCODE = '22023';
    END IF;
    INSERT INTO ops.job_events (job_id, event, actor, reason)
    VALUES (p_job_id, p_state, p_actor, COALESCE(p_error_code, 'job completed'));
    RETURN v_row;
END
$$;


-- =====================================================================================
-- 10. Privileges (data-model.md §9.2)
-- =====================================================================================
-- health_migrator owns everything. The other logins get only what is listed here.
-- New tables in later migrations are invisible to them until granted explicitly.

-- Nothing is executable by PUBLIC; grants below are explicit.
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA health, intake, assay, wellbeing, profile, access, ops FROM PUBLIC;

-- ---- health_agent: read-only clinical and wellbeing evidence, documents, profile ------
GRANT USAGE ON SCHEMA health, assay, wellbeing, profile TO health_agent;
GRANT SELECT ON health.schema_migrations, health.subjects, health.import_runs, health.source_files,
                health.source_records, health.observations, health.observation_sources,
                health.quality_issues, health.documents, health.exact_observations,
                health.accepted_intakes, health.medication_orders, health.pharmacy_sales,
                health.pharmacy_items, health.intake_laboratory_results
             TO health_agent;
-- Deletion receipts: only enough to exclude deleted documents (no actor or reason).
GRANT SELECT (document_id, subject_key, filed_document_id, source_file_id) ON health.document_deletions TO health_agent;
GRANT SELECT ON ALL TABLES IN SCHEMA assay TO health_agent;
GRANT SELECT ON ALL TABLES IN SCHEMA profile TO health_agent;
GRANT SELECT ON wellbeing.sleep_days, wellbeing.sleep_sessions, wellbeing.sleep_intervals,
                wellbeing.sleep_session_observations, wellbeing.sleep_interval_observations,
                wellbeing.weight_days, wellbeing.weight_samples, wellbeing.bp_measurements,
                wellbeing.heart_rate_days, wellbeing.heart_rate_samples,
                wellbeing.activity_sources, wellbeing.activity_days, wellbeing.activity_day_evidence,
                wellbeing.activity_hours, wellbeing.activity_hour_evidence, wellbeing.activity_workouts,
                wellbeing.activity_workout_evidence, wellbeing.workout_heart_rate
             TO health_agent;

-- ---- health_web_read: everything the UI shows, plus principal lookup -----------------
GRANT USAGE ON SCHEMA health, intake, assay, wellbeing, profile, access, ops TO health_web_read;
GRANT SELECT ON ALL TABLES IN SCHEMA health TO health_web_read;   -- includes the view
GRANT SELECT ON ALL TABLES IN SCHEMA intake TO health_web_read;   -- admin intake queue
GRANT SELECT ON ALL TABLES IN SCHEMA assay TO health_web_read;
GRANT SELECT ON ALL TABLES IN SCHEMA profile TO health_web_read;
GRANT SELECT ON wellbeing.sleep_days, wellbeing.sleep_sessions, wellbeing.sleep_intervals,
                wellbeing.sleep_session_observations, wellbeing.sleep_interval_observations,
                wellbeing.weight_days, wellbeing.weight_samples, wellbeing.bp_measurements,
                wellbeing.heart_rate_days, wellbeing.heart_rate_samples,
                wellbeing.activity_sources, wellbeing.activity_days, wellbeing.activity_day_evidence,
                wellbeing.activity_hours, wellbeing.activity_hour_evidence, wellbeing.activity_workouts,
                wellbeing.activity_workout_evidence, wellbeing.workout_heart_rate
             TO health_web_read;
GRANT SELECT ON ops.jobs, ops.job_events TO health_web_read;
GRANT SELECT ON access.principals TO health_web_read;

-- ---- health_web_write: write functions only, plus the reads those flows need --------
GRANT USAGE ON SCHEMA health, intake, profile, access, ops TO health_web_write;
GRANT EXECUTE ON FUNCTION
    health.delete_filed_document(TEXT, BIGINT, TEXT, INTEGER, TEXT, BOOLEAN, TEXT, TEXT, TEXT),
    health.create_subject(TEXT, TEXT, TEXT, TEXT),
    health.update_subject(TEXT, TEXT, TEXT, TEXT),
    health.set_default_subject(TEXT, TEXT),
    profile.add_entry(TEXT, TEXT, DATE, NUMERIC, DATE, BIGINT, TEXT),
    profile.add_muscle_mass(TEXT, DATE, NUMERIC, BIGINT, TEXT),
    profile.add_activity_goals(TEXT, INTEGER, INTEGER, BIGINT, TEXT),
    access.create_principal(TEXT, TEXT, TEXT, TEXT, TEXT),
    access.update_principal(BIGINT, TEXT, TEXT, BOOLEAN, TEXT),
    ops.request_job(UUID, TEXT, TEXT, JSONB, TEXT, TEXT),
    ops.cancel_job(UUID, TEXT, TEXT)
  TO health_web_write;
-- Subjects, profile revisions (expected-revision reads), deletion snapshot, jobs, principals.
GRANT SELECT ON health.subjects, health.schema_migrations, health.documents, health.source_files,
                health.accepted_intakes, health.document_deletions
             TO health_web_write;
GRANT SELECT ON intake.documents, intake.proposals TO health_web_write;
GRANT SELECT ON ALL TABLES IN SCHEMA profile TO health_web_write;
GRANT SELECT ON ops.jobs, ops.job_events TO health_web_write;
GRANT SELECT ON access.principals, access.principal_events TO health_web_write;

-- ---- health_stats_writer: stats refresh and job worker ------------------------------
GRANT USAGE ON SCHEMA health, profile, wellbeing, ops TO health_stats_writer;
GRANT SELECT ON ALL TABLES IN SCHEMA health TO health_stats_writer;
GRANT SELECT ON ALL TABLES IN SCHEMA profile TO health_stats_writer;
GRANT SELECT ON ALL TABLES IN SCHEMA wellbeing TO health_stats_writer;
GRANT INSERT, UPDATE, DELETE ON wellbeing.sleep_days, wellbeing.sleep_sessions, wellbeing.sleep_intervals,
                                wellbeing.sleep_session_observations, wellbeing.sleep_interval_observations,
                                wellbeing.weight_days, wellbeing.weight_samples, wellbeing.bp_measurements,
                                wellbeing.heart_rate_days, wellbeing.heart_rate_samples
                             TO health_stats_writer;
GRANT SELECT ON ops.lock_ids, ops.jobs TO health_stats_writer;
GRANT EXECUTE ON FUNCTION
    ops.lock_id(TEXT),
    ops.recover_interrupted_jobs(TEXT),
    ops.start_next_job(TEXT, UUID),
    ops.finish_job(UUID, TEXT, TEXT, TEXT),
    wellbeing.valid_flags(TEXT[])
  TO health_stats_writer;
