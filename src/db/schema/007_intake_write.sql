-- =====================================================================================
-- 007_intake_write.sql — intake write path: uploads, extraction, draft requests, review
-- =====================================================================================
-- Runs as health_migrator inside one transaction started by the migration runner.
-- Design: docs/spec/intake.md.
--
-- 1. ops.jobs kind 'intake_extract': extracts every received upload (worker). Enqueued by
--    intake.receive_upload() and intake.retry_extraction(), never by ops.request_job().
-- 2. intake.uploads: a received original until the worker extracts its page text; then the
--    row keeps the metadata and the bytes move to intake.documents (same id).
-- 3. intake.draft_requests: the marker the agent works from (requested → claimed →
--    proposed / failed; cancelled; superseded by a proposal from another author).
-- 4. intake.events: who did what to an upload (upload, extraction, draft requests,
--    proposals, decisions, filing). Retained intake tables have no author column.
-- 5. Functions (SECURITY DEFINER, lock clinical_filing): receive_upload, retry_extraction,
--    request_draft, cancel_draft, add_proposal, decide, file_unverified (web); claim_extraction,
--    record_extraction, fail_extraction (worker); claim_draft, fail_draft (agent side;
--    granted when the intake service gets its login).
-- 6. Grants.
--
-- The payload of a proposal is validated and hashed by the application (health_assist.intake,
-- the same model and canonical hash as the retained proposals); the functions bind every
-- write to the hashes the caller saw and refuse a stale view with SQLSTATE 40001.
--
-- Bundles: intake.uploads, intake.draft_requests and intake.events are new carried tables;
-- no column of an existing carried table changes. A 001_baseline bundle without them still
-- loads (they stay empty); see bundle/archive.py TABLE_ADDING_MIGRATIONS.

-- ---- 1. Job kind ----------------------------------------------------------------------
DO $$
DECLARE v_names TEXT[];
BEGIN
    SELECT array_agg(conname) INTO v_names FROM pg_constraint
     WHERE conrelid = 'ops.jobs'::regclass AND contype = 'c'
       AND pg_get_constraintdef(oid) LIKE '%database_check%import_clinical%refresh_wellbeing%';
    IF coalesce(array_length(v_names, 1), 0) <> 1 THEN
        RAISE EXCEPTION 'expected one kind check on ops.jobs, found %', v_names;
    END IF;
    EXECUTE format('ALTER TABLE ops.jobs DROP CONSTRAINT %I', v_names[1]);
END
$$;
ALTER TABLE ops.jobs ADD CONSTRAINT jobs_kind_known
    CHECK (kind IN ('database_check', 'validate_clinical', 'import_clinical', 'refresh_wellbeing', 'intake_extract'));

-- ---- 2. Uploads -----------------------------------------------------------------------
CREATE TABLE intake.uploads (
    id           UUID PRIMARY KEY,
    subject_key  TEXT NOT NULL REFERENCES health.subjects,
    sha256       TEXT NOT NULL CHECK (sha256 ~ '^[a-f0-9]{64}$'),
    filename     TEXT NOT NULL CHECK (length(filename) BETWEEN 1 AND 255 AND filename !~ '[[:cntrl:]/\\]'),
    media_type   TEXT NOT NULL
                 CHECK (media_type IN ('application/pdf', 'image/jpeg', 'image/png', 'text/markdown')),
    bytes        INTEGER NOT NULL CHECK (bytes BETWEEN 1 AND 10485760),
    original     BYTEA CHECK (original IS NULL OR octet_length(original) = bytes),
    channel      TEXT NOT NULL CHECK (channel IN ('web', 'telegram', 'cli')),
    uploaded_by  TEXT NOT NULL CHECK (length(uploaded_by) BETWEEN 1 AND 320),
    status       TEXT NOT NULL DEFAULT 'received' CHECK (status IN ('received', 'extracting', 'extracted', 'failed')),
    attempts     SMALLINT NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 10),
    failure_code TEXT CHECK (failure_code IN ('unsupported_file', 'encrypted_pdf', 'too_many_pages', 'unreadable',
                                              'too_much_text', 'extraction_error')),
    received_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at  TIMESTAMPTZ,
    UNIQUE (subject_key, sha256),
    UNIQUE (id, subject_key),
    CHECK ((status = 'extracted') = (original IS NULL)),
    CHECK ((status = 'failed') = (failure_code IS NOT NULL)),
    CHECK ((status IN ('extracted', 'failed')) = (finished_at IS NOT NULL))
);
COMMENT ON TABLE intake.uploads IS 'Received intake original until extraction; then metadata only (bytes move to intake.documents, same id)';
CREATE INDEX uploads_pending ON intake.uploads (received_at, id) WHERE status IN ('received', 'extracting');

-- ---- 3. Draft requests ----------------------------------------------------------------
CREATE TABLE intake.draft_requests (
    id              UUID PRIMARY KEY,
    document_id     UUID NOT NULL,
    subject_key     TEXT NOT NULL,
    base_revision   INTEGER,
    note            TEXT CHECK (length(note) BETWEEN 1 AND 1000),
    requested_by    TEXT NOT NULL CHECK (length(requested_by) BETWEEN 1 AND 320),
    channel         TEXT NOT NULL CHECK (channel IN ('web', 'telegram', 'cli')),
    consent_at      TIMESTAMPTZ NOT NULL,
    status          TEXT NOT NULL DEFAULT 'requested'
                    CHECK (status IN ('requested', 'claimed', 'proposed', 'failed', 'cancelled', 'superseded')),
    claimed_by      TEXT CHECK (length(claimed_by) BETWEEN 1 AND 320),
    claimed_at      TIMESTAMPTZ,
    lease_until     TIMESTAMPTZ,
    attempts        SMALLINT NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 10),
    result_revision INTEGER,
    failure_code    TEXT CHECK (failure_code IN ('unreadable', 'not_a_medical_document', 'needs_clearer_original',
                                                 'too_many_attempts', 'upload_changed')),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at     TIMESTAMPTZ,
    FOREIGN KEY (document_id, subject_key) REFERENCES intake.documents (id, subject_key),
    FOREIGN KEY (document_id, base_revision, subject_key) REFERENCES intake.proposals (document_id, revision, subject_key),
    FOREIGN KEY (document_id, result_revision, subject_key) REFERENCES intake.proposals (document_id, revision, subject_key),
    CHECK ((status = 'claimed') = (lease_until IS NOT NULL)),
    CHECK ((status = 'proposed') = (result_revision IS NOT NULL)),
    CHECK ((status = 'failed') = (failure_code IS NOT NULL)),
    CHECK ((status IN ('requested', 'claimed')) = (finished_at IS NULL)),
    CHECK ((claimed_at IS NULL) = (claimed_by IS NULL))
);
COMMENT ON TABLE intake.draft_requests IS 'Request for the agent to draft or revise a proposal (the marker it works from)';
CREATE UNIQUE INDEX draft_requests_one_open ON intake.draft_requests (document_id) WHERE status IN ('requested', 'claimed');
CREATE INDEX draft_requests_document ON intake.draft_requests (document_id, subject_key);
CREATE INDEX draft_requests_open ON intake.draft_requests (created_at, id) WHERE status IN ('requested', 'claimed');

-- ---- 4. Events --------------------------------------------------------------------------
-- document_id names an upload (intake.uploads) or a retained upload (intake.documents);
-- no foreign key, because an upload exists in one or both.
CREATE TABLE intake.events (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    document_id UUID NOT NULL,
    subject_key TEXT NOT NULL REFERENCES health.subjects,
    event       TEXT NOT NULL CHECK (event IN ('uploaded', 'extracted', 'extraction_failed', 'extraction_retried',
                                               'draft_requested', 'draft_cancelled', 'draft_claimed', 'draft_failed',
                                               'proposed', 'decided', 'filed_unverified')),
    revision    INTEGER CHECK (revision > 0),
    actor       TEXT NOT NULL CHECK (length(actor) BETWEEN 1 AND 320),
    detail      JSONB NOT NULL DEFAULT '{}'
                CHECK (jsonb_typeof(detail) = 'object' AND octet_length(detail::text) <= 4096),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
COMMENT ON TABLE intake.events IS 'Audit of intake actions (actor, revision, codes and counts; never document content)';
CREATE INDEX events_document ON intake.events (document_id, id);

-- ---- 5. Functions -------------------------------------------------------------------------

-- Shared argument checks.
CREATE FUNCTION intake.check_actor(p_actor TEXT) RETURNS void
    LANGUAGE plpgsql IMMUTABLE SET search_path = pg_catalog
AS $$
BEGIN
    IF p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320 THEN
        RAISE EXCEPTION 'invalid actor' USING ERRCODE = '22023';
    END IF;
END
$$;

-- Enqueue the extraction job unless one is already queued (at most one queued; a running
-- job may miss a new upload, so a new one is queued beside it). Not subject to the
-- four-job limit of ops.request_job(): an upload must never be refused for a busy queue.
CREATE FUNCTION intake.enqueue_extraction(p_actor TEXT) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, ops
AS $$
DECLARE v_id UUID;
BEGIN
    PERFORM pg_advisory_xact_lock(ops.lock_id('ops_queue'));
    IF EXISTS (SELECT 1 FROM ops.jobs WHERE kind = 'intake_extract' AND state = 'queued') THEN
        RETURN;
    END IF;
    v_id := gen_random_uuid();
    INSERT INTO ops.jobs (id, kind, subject_key, params, requested_by, reason)
    VALUES (v_id, 'intake_extract', NULL, '{}', p_actor, 'extract received intake uploads');
    INSERT INTO ops.job_events (job_id, event, actor, reason)
    VALUES (v_id, 'queued', p_actor, 'extract received intake uploads');
END
$$;

-- Store an uploaded original and queue its extraction. Idempotent by content: the same
-- bytes for the same subject return the existing upload (or retained document) with
-- duplicate = true. The SHA-256 is computed here, never taken from the caller.
CREATE FUNCTION intake.receive_upload(
    p_id          UUID,
    p_subject_key TEXT,
    p_filename    TEXT,
    p_media_type  TEXT,
    p_original    BYTEA,
    p_channel     TEXT,
    p_actor       TEXT
) RETURNS TABLE (document_id UUID, sha256 TEXT, status TEXT, duplicate BOOLEAN)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, intake
AS $$
DECLARE
    v_sha    TEXT;
    v_id     UUID;
    v_status TEXT;
BEGIN
    PERFORM intake.check_actor(p_actor);
    IF p_id IS NULL OR p_subject_key IS NULL OR p_original IS NULL
       OR NOT EXISTS (SELECT 1 FROM health.subjects s WHERE s.subject_key = p_subject_key) THEN
        RAISE EXCEPTION 'invalid upload' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('clinical_filing'));
    v_sha := encode(pg_catalog.sha256(p_original), 'hex');

    SELECT d.id INTO v_id FROM intake.documents d WHERE d.subject_key = p_subject_key AND d.sha256 = v_sha;
    IF FOUND THEN
        RETURN QUERY SELECT v_id, v_sha, 'extracted'::text, true;
        RETURN;
    END IF;
    SELECT u.id, u.status INTO v_id, v_status FROM intake.uploads u
     WHERE u.subject_key = p_subject_key AND u.sha256 = v_sha;
    IF FOUND THEN
        RETURN QUERY SELECT v_id, v_sha, v_status, true;
        RETURN;
    END IF;

    INSERT INTO intake.uploads (id, subject_key, sha256, filename, media_type, bytes, original, channel, uploaded_by)
    VALUES (p_id, p_subject_key, v_sha, p_filename, p_media_type, octet_length(p_original), p_original,
            p_channel, p_actor);
    INSERT INTO intake.events (document_id, subject_key, event, actor, detail)
    VALUES (p_id, p_subject_key, 'uploaded', p_actor,
            jsonb_build_object('channel', p_channel, 'media_type', p_media_type, 'bytes', octet_length(p_original)));
    PERFORM intake.enqueue_extraction(p_actor);
    RETURN QUERY SELECT p_id, v_sha, 'received'::text, false;
END
$$;

-- Queue a failed extraction again.
CREATE FUNCTION intake.retry_extraction(p_id UUID, p_subject_key TEXT, p_actor TEXT) RETURNS intake.uploads
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, intake
AS $$
DECLARE v_row intake.uploads;
BEGIN
    PERFORM intake.check_actor(p_actor);
    PERFORM pg_advisory_xact_lock(ops.lock_id('clinical_filing'));
    UPDATE intake.uploads SET status = 'received', failure_code = NULL, finished_at = NULL, attempts = 0
     WHERE id = p_id AND subject_key = p_subject_key AND status = 'failed'
    RETURNING * INTO v_row;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'only a failed extraction can be retried' USING ERRCODE = '22023';
    END IF;
    INSERT INTO intake.events (document_id, subject_key, event, actor) VALUES (p_id, p_subject_key, 'extraction_retried', p_actor);
    PERFORM intake.enqueue_extraction(p_actor);
    RETURN v_row;
END
$$;

-- Worker: claim the oldest upload waiting for extraction ('extracting' again after a
-- crash). After three attempts an upload fails with extraction_error. NULL when none.
CREATE FUNCTION intake.claim_extraction(p_actor TEXT) RETURNS intake.uploads
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, intake
AS $$
DECLARE v_row intake.uploads;
BEGIN
    PERFORM intake.check_actor(p_actor);
    LOOP
        SELECT * INTO v_row FROM intake.uploads
         WHERE status IN ('received', 'extracting')
         ORDER BY received_at, id LIMIT 1
           FOR UPDATE SKIP LOCKED;
        IF NOT FOUND THEN
            RETURN NULL;
        END IF;
        IF v_row.attempts >= 3 THEN
            UPDATE intake.uploads SET status = 'failed', failure_code = 'extraction_error', finished_at = now()
             WHERE id = v_row.id;
            INSERT INTO intake.events (document_id, subject_key, event, actor, detail)
            VALUES (v_row.id, v_row.subject_key, 'extraction_failed', p_actor,
                    jsonb_build_object('code', 'extraction_error', 'attempts', v_row.attempts));
            CONTINUE;
        END IF;
        UPDATE intake.uploads SET status = 'extracting', attempts = attempts + 1 WHERE id = v_row.id
        RETURNING * INTO v_row;
        RETURN v_row;
    END LOOP;
END
$$;

-- Worker: store the extracted pages. Moves the bytes into intake.documents (same id).
CREATE FUNCTION intake.record_extraction(p_id UUID, p_pages JSONB, p_method TEXT, p_actor TEXT) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, intake
AS $$
DECLARE v_row intake.uploads;
BEGIN
    PERFORM intake.check_actor(p_actor);
    IF p_method IS NULL OR p_method NOT IN ('pdf_text', 'local_ocr', 'pdf_text_and_local_ocr', 'markdown_text')
       OR p_pages IS NULL OR jsonb_typeof(p_pages) <> 'array'
       OR EXISTS (SELECT 1 FROM jsonb_array_elements(p_pages) page WHERE jsonb_typeof(page) <> 'string') THEN
        RAISE EXCEPTION 'invalid extraction' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('clinical_filing'));
    SELECT * INTO v_row FROM intake.uploads WHERE id = p_id FOR UPDATE;
    IF NOT FOUND OR v_row.status <> 'extracting' THEN
        RAISE EXCEPTION 'upload is not being extracted' USING ERRCODE = '22023';
    END IF;
    IF encode(pg_catalog.sha256(v_row.original), 'hex') <> v_row.sha256 THEN
        RAISE EXCEPTION 'stored original failed its integrity check' USING ERRCODE = '22023';
    END IF;
    INSERT INTO intake.documents (id, subject_key, sha256, filename, media_type, original, pages, extraction_method,
                                  received_at)
    VALUES (v_row.id, v_row.subject_key, v_row.sha256, v_row.filename, v_row.media_type, v_row.original, p_pages,
            p_method, v_row.received_at);
    UPDATE intake.uploads SET status = 'extracted', original = NULL, finished_at = now() WHERE id = p_id;
    INSERT INTO intake.events (document_id, subject_key, event, actor, detail)
    VALUES (p_id, v_row.subject_key, 'extracted', p_actor,
            jsonb_build_object('pages', jsonb_array_length(p_pages), 'method', p_method));
END
$$;

-- Worker: the upload cannot be extracted (code only; nothing of the content).
CREATE FUNCTION intake.fail_extraction(p_id UUID, p_code TEXT, p_actor TEXT) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, intake
AS $$
DECLARE v_subject TEXT;
BEGIN
    PERFORM intake.check_actor(p_actor);
    PERFORM pg_advisory_xact_lock(ops.lock_id('clinical_filing'));
    UPDATE intake.uploads SET status = 'failed', failure_code = p_code, finished_at = now()
     WHERE id = p_id AND status = 'extracting'
    RETURNING subject_key INTO v_subject;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'upload is not being extracted' USING ERRCODE = '22023';
    END IF;
    INSERT INTO intake.events (document_id, subject_key, event, actor, detail)
    VALUES (p_id, v_subject, 'extraction_failed', p_actor, jsonb_build_object('code', p_code));
END
$$;

-- The active (not deleted) upload of a subject, locked; raises 22023 when missing or
-- deleted, 40001 when its hash is not the one the caller saw.
CREATE FUNCTION intake.lock_document(p_id UUID, p_subject_key TEXT, p_expected_source TEXT) RETURNS intake.documents
    LANGUAGE plpgsql
    SET search_path = pg_catalog, intake
AS $$
DECLARE v_row intake.documents;
BEGIN
    SELECT * INTO v_row FROM intake.documents WHERE id = p_id AND subject_key = p_subject_key FOR UPDATE;
    IF NOT FOUND OR EXISTS (SELECT 1 FROM health.document_deletions x WHERE x.document_id = p_id) THEN
        RAISE EXCEPTION 'upload not found' USING ERRCODE = '22023';
    END IF;
    IF v_row.sha256 IS DISTINCT FROM p_expected_source THEN
        RAISE EXCEPTION 'upload changed' USING ERRCODE = '40001';
    END IF;
    RETURN v_row;
END
$$;

-- Ask the agent to draft (base NULL) or revise (base = latest revision) a proposal. The
-- request records the requester's consent to send the page text to the configured model.
-- Idempotent by id. One open request per upload (23505 otherwise).
CREATE FUNCTION intake.request_draft(
    p_id              UUID,
    p_document_id     UUID,
    p_subject_key     TEXT,
    p_expected_source TEXT,
    p_base_revision   INTEGER,
    p_note            TEXT,
    p_channel         TEXT,
    p_actor           TEXT
) RETURNS intake.draft_requests
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, intake
AS $$
DECLARE
    v_row    intake.draft_requests;
    v_latest INTEGER;
    v_note   TEXT := NULLIF(btrim(p_note), '');
BEGIN
    PERFORM intake.check_actor(p_actor);
    IF p_id IS NULL THEN
        RAISE EXCEPTION 'invalid draft request' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('clinical_filing'));
    SELECT * INTO v_row FROM intake.draft_requests WHERE id = p_id;
    IF FOUND THEN
        IF v_row.document_id <> p_document_id OR v_row.subject_key <> p_subject_key
           OR v_row.base_revision IS DISTINCT FROM p_base_revision OR v_row.note IS DISTINCT FROM v_note
           OR v_row.requested_by <> p_actor THEN
            RAISE EXCEPTION 'request identity conflict' USING ERRCODE = '23505';
        END IF;
        RETURN v_row;
    END IF;
    PERFORM intake.lock_document(p_document_id, p_subject_key, p_expected_source);
    IF EXISTS (SELECT 1 FROM health.accepted_intakes a WHERE a.document_id = p_document_id) THEN
        RAISE EXCEPTION 'accepted uploads are immutable' USING ERRCODE = '22023';
    END IF;
    SELECT max(revision) INTO v_latest FROM intake.proposals WHERE document_id = p_document_id;
    IF p_base_revision IS NOT NULL AND p_base_revision IS DISTINCT FROM v_latest THEN
        RAISE EXCEPTION 'a revision request must start from the latest revision' USING ERRCODE = '40001';
    END IF;
    INSERT INTO intake.draft_requests (id, document_id, subject_key, base_revision, note, requested_by, channel, consent_at)
    VALUES (p_id, p_document_id, p_subject_key, p_base_revision, v_note, p_actor, p_channel, now())
    RETURNING * INTO v_row;
    INSERT INTO intake.events (document_id, subject_key, event, revision, actor, detail)
    VALUES (p_document_id, p_subject_key, 'draft_requested', p_base_revision, p_actor,
            jsonb_build_object('request_id', p_id, 'channel', p_channel));
    RETURN v_row;
END
$$;

-- Withdraw an open draft request.
CREATE FUNCTION intake.cancel_draft(p_id UUID, p_subject_key TEXT, p_actor TEXT) RETURNS intake.draft_requests
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, intake
AS $$
DECLARE v_row intake.draft_requests;
BEGIN
    PERFORM intake.check_actor(p_actor);
    PERFORM pg_advisory_xact_lock(ops.lock_id('clinical_filing'));
    UPDATE intake.draft_requests SET status = 'cancelled', lease_until = NULL, finished_at = now()
     WHERE id = p_id AND subject_key = p_subject_key AND status IN ('requested', 'claimed')
    RETURNING * INTO v_row;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'only an open draft request can be cancelled' USING ERRCODE = '22023';
    END IF;
    INSERT INTO intake.events (document_id, subject_key, event, actor, detail)
    VALUES (v_row.document_id, p_subject_key, 'draft_cancelled', p_actor, jsonb_build_object('request_id', p_id));
    RETURN v_row;
END
$$;

-- Agent: claim an open request (the given one, or the oldest) for 20 minutes. An expired
-- claim is open again; the third claim is the last. Requests whose upload was accepted or
-- deleted meanwhile are cancelled. NULL when none.
CREATE FUNCTION intake.claim_draft(p_id UUID, p_actor TEXT) RETURNS intake.draft_requests
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, intake
AS $$
DECLARE v_row intake.draft_requests;
BEGIN
    PERFORM intake.check_actor(p_actor);
    PERFORM pg_advisory_xact_lock(ops.lock_id('clinical_filing'));
    LOOP
        SELECT * INTO v_row FROM intake.draft_requests
         WHERE (p_id IS NULL OR id = p_id)
           AND (status = 'requested' OR (status = 'claimed' AND lease_until < now()))
         ORDER BY created_at, id LIMIT 1
           FOR UPDATE;
        IF NOT FOUND THEN
            RETURN NULL;
        END IF;
        IF EXISTS (SELECT 1 FROM health.accepted_intakes a WHERE a.document_id = v_row.document_id)
           OR EXISTS (SELECT 1 FROM health.document_deletions x WHERE x.document_id = v_row.document_id) THEN
            UPDATE intake.draft_requests SET status = 'failed', failure_code = 'upload_changed', lease_until = NULL,
                   finished_at = now() WHERE id = v_row.id;
            CONTINUE;
        END IF;
        IF v_row.attempts >= 3 THEN
            UPDATE intake.draft_requests SET status = 'failed', failure_code = 'too_many_attempts', lease_until = NULL,
                   finished_at = now() WHERE id = v_row.id;
            INSERT INTO intake.events (document_id, subject_key, event, actor, detail)
            VALUES (v_row.document_id, v_row.subject_key, 'draft_failed', p_actor,
                    jsonb_build_object('request_id', v_row.id, 'code', 'too_many_attempts'));
            CONTINUE;
        END IF;
        UPDATE intake.draft_requests
           SET status = 'claimed', claimed_by = p_actor, claimed_at = now(), lease_until = now() + interval '20 minutes',
               attempts = attempts + 1
         WHERE id = v_row.id
        RETURNING * INTO v_row;
        INSERT INTO intake.events (document_id, subject_key, event, revision, actor, detail)
        VALUES (v_row.document_id, v_row.subject_key, 'draft_claimed', v_row.base_revision, p_actor,
                jsonb_build_object('request_id', v_row.id, 'attempt', v_row.attempts));
        RETURN v_row;
    END LOOP;
END
$$;

-- Agent: close a claimed request without a proposal.
CREATE FUNCTION intake.fail_draft(p_id UUID, p_code TEXT, p_actor TEXT) RETURNS intake.draft_requests
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, intake
AS $$
DECLARE v_row intake.draft_requests;
BEGIN
    PERFORM intake.check_actor(p_actor);
    IF p_code IS NULL OR p_code NOT IN ('unreadable', 'not_a_medical_document', 'needs_clearer_original') THEN
        RAISE EXCEPTION 'invalid failure code' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('clinical_filing'));
    UPDATE intake.draft_requests SET status = 'failed', failure_code = p_code, lease_until = NULL, finished_at = now()
     WHERE id = p_id AND status = 'claimed' AND claimed_by = p_actor
    RETURNING * INTO v_row;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'only a claimed draft request can fail' USING ERRCODE = '22023';
    END IF;
    INSERT INTO intake.events (document_id, subject_key, event, actor, detail)
    VALUES (v_row.document_id, v_row.subject_key, 'draft_failed', p_actor,
            jsonb_build_object('request_id', p_id, 'code', p_code));
    RETURN v_row;
END
$$;

-- Add the next proposal revision. p_expected_revision is the latest revision the author
-- saw (NULL: none). The payload and its hash come from the application, which validated
-- the payload against the page text. With p_request_id (the agent) the claimed request
-- is completed; without (a person, through the form) an open request is superseded.
-- Repeating the latest payload returns it with duplicate = true.
CREATE FUNCTION intake.add_proposal(
    p_document_id       UUID,
    p_subject_key       TEXT,
    p_expected_source   TEXT,
    p_expected_revision INTEGER,
    p_payload           JSONB,
    p_sha256            TEXT,
    p_request_id        UUID,
    p_actor             TEXT
) RETURNS TABLE (revision INTEGER, sha256 TEXT, duplicate BOOLEAN)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, intake
AS $$
DECLARE
    v_latest  RECORD;
    v_request intake.draft_requests;
    v_next    INTEGER;
BEGIN
    PERFORM intake.check_actor(p_actor);
    IF p_payload IS NULL OR jsonb_typeof(p_payload) <> 'object' OR p_sha256 IS NULL OR p_sha256 !~ '^[a-f0-9]{64}$' THEN
        RAISE EXCEPTION 'invalid proposal' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('clinical_filing'));
    PERFORM intake.lock_document(p_document_id, p_subject_key, p_expected_source);
    IF EXISTS (SELECT 1 FROM health.accepted_intakes a WHERE a.document_id = p_document_id) THEN
        RAISE EXCEPTION 'accepted uploads are immutable' USING ERRCODE = '22023';
    END IF;
    SELECT p.revision, p.sha256 INTO v_latest FROM intake.proposals p
     WHERE p.document_id = p_document_id ORDER BY p.revision DESC LIMIT 1;
    IF v_latest.revision IS DISTINCT FROM p_expected_revision THEN
        RAISE EXCEPTION 'a newer revision exists' USING ERRCODE = '40001';
    END IF;

    IF p_request_id IS NOT NULL THEN
        SELECT * INTO v_request FROM intake.draft_requests r
         WHERE r.id = p_request_id AND r.document_id = p_document_id FOR UPDATE;
        IF NOT FOUND OR v_request.status <> 'claimed' OR v_request.claimed_by <> p_actor
           OR v_request.lease_until < now() THEN
            RAISE EXCEPTION 'the draft request is not claimed by this actor' USING ERRCODE = '22023';
        END IF;
    END IF;

    IF v_latest.sha256 = p_sha256 THEN
        v_next := v_latest.revision;
    ELSE
        v_next := COALESCE(v_latest.revision, 0) + 1;
        INSERT INTO intake.proposals (document_id, revision, subject_key, sha256, payload)
        VALUES (p_document_id, v_next, p_subject_key, p_sha256, p_payload);
        INSERT INTO intake.events (document_id, subject_key, event, revision, actor, detail)
        VALUES (p_document_id, p_subject_key, 'proposed', v_next, p_actor,
                jsonb_build_object('author', CASE WHEN p_request_id IS NULL THEN 'form' ELSE 'agent' END,
                                   'request_id', p_request_id));
    END IF;

    IF p_request_id IS NOT NULL THEN
        UPDATE intake.draft_requests SET status = 'proposed', result_revision = v_next, lease_until = NULL,
               finished_at = now() WHERE id = p_request_id;
    ELSIF v_latest.sha256 IS DISTINCT FROM p_sha256 THEN
        UPDATE intake.draft_requests SET status = 'superseded', lease_until = NULL, finished_at = now()
         WHERE document_id = p_document_id AND status IN ('requested', 'claimed');
    END IF;
    RETURN QUERY SELECT v_next, p_sha256, v_latest.sha256 IS NOT DISTINCT FROM p_sha256;
END
$$;

-- File an upload's page text as an unverified document (no structured facts). Idempotent:
-- an upload already filed (unverified or accepted) returns its document, duplicate = true.
CREATE FUNCTION intake.file_unverified(p_document_id UUID, p_subject_key TEXT, p_expected_source TEXT, p_actor TEXT)
    RETURNS TABLE (filed_document_id BIGINT, duplicate BOOLEAN)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, intake
AS $$
DECLARE
    v_doc      intake.documents;
    v_path     TEXT;
    v_file_id  BIGINT;
    v_filed_id BIGINT;
    v_markdown BOOLEAN;
    v_content  TEXT;
BEGIN
    PERFORM intake.check_actor(p_actor);
    PERFORM pg_advisory_xact_lock(ops.lock_id('clinical_filing'));
    v_doc := intake.lock_document(p_document_id, p_subject_key, p_expected_source);
    IF encode(pg_catalog.sha256(v_doc.original), 'hex') <> v_doc.sha256 THEN
        RAISE EXCEPTION 'stored original failed its integrity check' USING ERRCODE = '22023';
    END IF;
    v_path := 'intake/' || v_doc.sha256 || '.' || intake.file_suffix(v_doc.media_type);
    SELECT d.id INTO v_filed_id FROM health.source_files f
      JOIN health.documents d ON d.source_file_id = f.id AND d.subject_key = f.subject_key
     WHERE f.subject_key = p_subject_key AND f.path = v_path;
    IF FOUND THEN
        RETURN QUERY SELECT v_filed_id, true;
        RETURN;
    END IF;

    v_markdown := v_doc.media_type = 'text/markdown';
    INSERT INTO health.source_files (subject_key, path, sha256, bytes, kind)
    VALUES (p_subject_key, v_path, v_doc.sha256, octet_length(v_doc.original), 'unverified_document')
    RETURNING id INTO v_file_id;
    v_content := E'UNVERIFIED DOCUMENT TRANSCRIPTION\n'
        || 'Filed for reference only. '
        || CASE WHEN v_markdown THEN 'Markdown source text has not been clinically verified.' ELSE 'OCR may be inaccurate.' END
        || E' This is not a verified prescription, medication order, diagnosis, purchase, administration or adherence.\n\n'
        || 'Original filename: ' || v_doc.filename || E'\n'
        || 'Source SHA-256: ' || v_doc.sha256 || E'\n'
        || 'Extraction method: ' || v_doc.extraction_method || E'\n\n'
        || intake.pages_text(v_doc.pages, CASE WHEN v_markdown THEN 'Section ' ELSE 'Page ' END);
    INSERT INTO health.documents (source_file_id, subject_key, kind, content, trust_note)
    VALUES (v_file_id, p_subject_key, 'unverified_document', v_content,
            'User-requested archive only. '
            || CASE WHEN v_markdown THEN 'Unverified Markdown source text' ELSE 'Unverified OCR transcription' END
            || '; not an accepted prescription, medication order, diagnosis or purchase.')
    RETURNING id INTO v_filed_id;
    INSERT INTO intake.events (document_id, subject_key, event, actor, detail)
    VALUES (p_document_id, p_subject_key, 'filed_unverified', p_actor, jsonb_build_object('filed_document_id', v_filed_id));
    RETURN QUERY SELECT v_filed_id, false;
END
$$;

CREATE FUNCTION intake.file_suffix(p_media_type TEXT) RETURNS TEXT
    LANGUAGE sql IMMUTABLE SET search_path = pg_catalog
AS $$
    SELECT CASE p_media_type WHEN 'application/pdf' THEN 'pdf' WHEN 'image/jpeg' THEN 'jpg'
                             WHEN 'image/png' THEN 'png' WHEN 'text/markdown' THEN 'md' END
$$;

CREATE FUNCTION intake.pages_text(p_pages JSONB, p_label TEXT) RETURNS TEXT
    LANGUAGE sql IMMUTABLE SET search_path = pg_catalog
AS $$
    SELECT COALESCE(string_agg(p_label || page.n || E'\n' || page.text, E'\n\n' ORDER BY page.n), '')
      FROM jsonb_array_elements_text(p_pages) WITH ORDINALITY AS page(text, n)
$$;

-- Decide on the latest revision: accept, reject or defer. The caller binds the upload hash,
-- revision and proposal hash it reviewed (40001 when any changed). Accepting a proposal
-- with clarifications needs p_acknowledge_clarifications. Accepting files the upload: a
-- clinical source file intake/<sha256>.<ext>, its health.documents text (replacing an
-- unverified filing), the accepted snapshot and the filed rows (medication orders, pharmacy
-- sale and items, laboratory lines as written). Accepted uploads are immutable.
CREATE FUNCTION intake.decide(
    p_document_id                UUID,
    p_subject_key                TEXT,
    p_expected_source            TEXT,
    p_expected_revision          INTEGER,
    p_expected_proposal          TEXT,
    p_decision                   TEXT,
    p_reason                     TEXT,
    p_acknowledge_clarifications BOOLEAN,
    p_actor                      TEXT
) RETURNS intake.decisions
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, intake
AS $$
DECLARE
    v_doc       intake.documents;
    v_proposal  intake.proposals;
    v_previous  TEXT;
    v_count     INTEGER;
    v_ack       BOOLEAN := COALESCE(p_acknowledge_clarifications, false);
    v_decision  intake.decisions;
    v_path      TEXT;
    v_file_id   BIGINT;
    v_payload   JSONB;
    v_note      TEXT;
BEGIN
    PERFORM intake.check_actor(p_actor);
    IF p_decision IS NULL OR p_decision NOT IN ('accept', 'reject', 'defer')
       OR p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 1 AND 2000 THEN
        RAISE EXCEPTION 'invalid decision' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('clinical_filing'));
    v_doc := intake.lock_document(p_document_id, p_subject_key, p_expected_source);
    IF EXISTS (SELECT 1 FROM health.accepted_intakes a WHERE a.document_id = p_document_id) THEN
        RAISE EXCEPTION 'accepted uploads are immutable' USING ERRCODE = '22023';
    END IF;
    SELECT * INTO v_proposal FROM intake.proposals p WHERE p.document_id = p_document_id
     ORDER BY p.revision DESC LIMIT 1;
    IF NOT FOUND OR v_proposal.revision IS DISTINCT FROM p_expected_revision
       OR v_proposal.sha256 IS DISTINCT FROM p_expected_proposal THEN
        RAISE EXCEPTION 'the reviewed revision is no longer the latest' USING ERRCODE = '40001';
    END IF;
    IF encode(pg_catalog.sha256(v_doc.original), 'hex') <> v_doc.sha256 THEN
        RAISE EXCEPTION 'stored original failed its integrity check' USING ERRCODE = '22023';
    END IF;
    v_payload := v_proposal.payload;
    v_count := CASE WHEN jsonb_typeof(v_payload -> 'clarifications') = 'array'
                    THEN jsonb_array_length(v_payload -> 'clarifications') ELSE 0 END;
    IF p_decision = 'accept' AND v_count > 0 AND NOT v_ack THEN
        RAISE EXCEPTION 'the proposal has % unresolved clarification(s); acknowledge them to accept', v_count
            USING ERRCODE = '22023';
    END IF;
    IF v_ack AND (p_decision <> 'accept' OR v_count = 0) THEN
        RAISE EXCEPTION 'acknowledging clarifications applies only to accepting a proposal that has them'
            USING ERRCODE = '22023';
    END IF;
    SELECT d.decision INTO v_previous FROM intake.decisions d
     WHERE d.document_id = p_document_id AND d.revision = v_proposal.revision ORDER BY d.id DESC LIMIT 1;
    IF p_decision = 'accept' AND v_previous IN ('reject', 'correct') THEN
        RAISE EXCEPTION 'this revision was rejected; write a new revision' USING ERRCODE = '22023';
    END IF;

    INSERT INTO intake.decisions (document_id, revision, subject_key, proposal_sha256, decision, reviewer, reason,
                                  clarifications_acknowledged)
    VALUES (p_document_id, v_proposal.revision, p_subject_key, v_proposal.sha256, p_decision, p_actor, btrim(p_reason), v_ack)
    RETURNING * INTO v_decision;
    INSERT INTO intake.events (document_id, subject_key, event, revision, actor, detail)
    VALUES (p_document_id, p_subject_key, 'decided', v_proposal.revision, p_actor,
            jsonb_build_object('decision', p_decision, 'decision_id', v_decision.id));
    UPDATE intake.draft_requests SET status = 'superseded', lease_until = NULL, finished_at = now()
     WHERE document_id = p_document_id AND status IN ('requested', 'claimed') AND p_decision = 'accept';
    IF p_decision <> 'accept' THEN
        RETURN v_decision;
    END IF;

    -- ---- Filing ----
    v_path := 'intake/' || v_doc.sha256 || '.' || intake.file_suffix(v_doc.media_type);
    SELECT f.id INTO v_file_id FROM health.source_files f WHERE f.subject_key = p_subject_key AND f.path = v_path;
    IF FOUND THEN
        UPDATE health.source_files SET kind = v_payload ->> 'document_type' WHERE id = v_file_id;
    ELSE
        INSERT INTO health.source_files (subject_key, path, sha256, bytes, kind)
        VALUES (p_subject_key, v_path, v_doc.sha256, octet_length(v_doc.original), v_payload ->> 'document_type')
        RETURNING id INTO v_file_id;
    END IF;
    INSERT INTO health.accepted_intakes (document_id, subject_key, revision, proposal_sha256, source_file_id, decision_id, payload)
    VALUES (p_document_id, p_subject_key, v_proposal.revision, v_proposal.sha256, v_file_id, v_decision.id, v_payload);

    v_note := 'Human-reviewed transcription, not clinician validation. Prescription is not adherence; purchase is not '
              'administration. Lab assay/unit mappings are not approved for numeric summaries.';
    IF v_ack THEN
        v_note := v_note || format(' Reviewer explicitly accepted with %s unresolved clarification(s) retained in the proposal.',
                                   v_count);
    END IF;
    INSERT INTO health.documents (source_file_id, subject_key, kind, content, trust_note)
    VALUES (v_file_id, p_subject_key, v_payload ->> 'document_type',
            (v_payload ->> 'title')
            || E'\n\nHuman-reviewed transcription, not clinician validation. Model summary is a draft.\n'
            || jsonb_pretty(v_payload)
            || E'\n\nExtracted source pages (untrusted document content):\n'
            || intake.pages_text(v_doc.pages, 'Page '),
            v_note)
    ON CONFLICT (source_file_id) DO UPDATE
        SET kind = EXCLUDED.kind, content = EXCLUDED.content, trust_note = EXCLUDED.trust_note, updated_at = now();

    INSERT INTO health.medication_orders (document_id, subject_key, drug_name, strength, formulation, dose, route,
                                          schedule_text, start_date, end_date, indication_text, indication_source, evidence)
    SELECT p_document_id, p_subject_key, m ->> 'drug_name', m ->> 'strength', m ->> 'formulation', m ->> 'dose',
           m ->> 'route', m ->> 'schedule_text', (m ->> 'start_date')::date, (m ->> 'end_date')::date,
           m ->> 'indication_text', COALESCE(m ->> 'indication_source', 'not_documented'), m
      FROM jsonb_array_elements(COALESCE(v_payload -> 'medications', '[]')) AS m;

    IF jsonb_typeof(v_payload -> 'pharmacy') = 'object' THEN
        INSERT INTO health.pharmacy_sales (document_id, subject_key, sale_date, pharmacy_name, currency, currency_source,
                                           total_price, evidence)
        SELECT p_document_id, p_subject_key, (s ->> 'sale_date')::date, s ->> 'pharmacy_name', s ->> 'currency',
               COALESCE(s ->> 'currency_source', 'explicit_document'), (s ->> 'total_price')::numeric, s
          FROM (SELECT v_payload -> 'pharmacy' AS s) sale;
        INSERT INTO health.pharmacy_items (document_id, subject_key, product_name, quantity, unit_price, line_total, evidence)
        SELECT p_document_id, p_subject_key, i ->> 'product_name', (i ->> 'quantity')::numeric,
               (i ->> 'unit_price')::numeric, (i ->> 'line_total')::numeric, i
          FROM jsonb_array_elements(COALESCE(v_payload #> '{pharmacy,items}', '[]')) AS i;
    END IF;

    INSERT INTO health.intake_laboratory_results (document_id, subject_key, test_name, collection_date, result_text, unit,
                                                  reference_text, specimen, method, laboratory, accession, evidence)
    SELECT p_document_id, p_subject_key, l ->> 'test_name', (l ->> 'collection_date')::date, l ->> 'result_text',
           l ->> 'unit', l ->> 'reference_text', l ->> 'specimen', l ->> 'method', l ->> 'laboratory', l ->> 'accession', l
      FROM jsonb_array_elements(COALESCE(v_payload -> 'laboratories', '[]')) AS l;
    RETURN v_decision;
END
$$;

-- ---- 6. Grants ----------------------------------------------------------------------------
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA intake FROM PUBLIC;

GRANT EXECUTE ON FUNCTION
    intake.receive_upload(UUID, TEXT, TEXT, TEXT, BYTEA, TEXT, TEXT),
    intake.retry_extraction(UUID, TEXT, TEXT),
    intake.request_draft(UUID, UUID, TEXT, TEXT, INTEGER, TEXT, TEXT, TEXT),
    intake.cancel_draft(UUID, TEXT, TEXT),
    intake.add_proposal(UUID, TEXT, TEXT, INTEGER, JSONB, TEXT, UUID, TEXT),
    intake.decide(UUID, TEXT, TEXT, INTEGER, TEXT, TEXT, TEXT, BOOLEAN, TEXT),
    intake.file_unverified(UUID, TEXT, TEXT, TEXT)
  TO health_web_write;
GRANT EXECUTE ON FUNCTION
    intake.claim_extraction(TEXT),
    intake.record_extraction(UUID, JSONB, TEXT, TEXT),
    intake.fail_extraction(UUID, TEXT, TEXT)
  TO health_stats_writer;
-- claim_draft and fail_draft: granted to the intake service login when it is added.

GRANT SELECT ON intake.uploads, intake.draft_requests, intake.events TO health_web_read;
