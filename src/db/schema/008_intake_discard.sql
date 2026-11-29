-- =====================================================================================
-- 008_intake_discard.sql — discard and reopen intake uploads
-- =====================================================================================
-- Runs as health_migrator inside one transaction started by the migration runner.
--
-- A person can take an upload out of the process (wrong file, a better scan exists) and
-- bring it back. Nothing is deleted: the state is the latest 'discarded' / 'reopened'
-- event in intake.events; an upload whose text was not read yet is failed with the code
-- 'discarded'. A discarded upload is hidden from the queue; drafting, proposals, decisions
-- and filing are refused until it is reopened. Uploading the same bytes again reopens it.
-- Accepted or filed uploads cannot be discarded (a filed document has its own deletion).
--
-- 1. Vocabulary: event 'discarded' and 'reopened'; upload failure code 'discarded'.
-- 2. intake.is_discarded(); lock_document() and receive_upload() learn the state.
-- 3. intake.discard_upload(), intake.reopen_upload().
-- 4. Grants.
--
-- Bundles: only CHECK constraints and functions change; no column of a carried table
-- changes, so bundles keep the 001_baseline layout (LAYOUT_COMPATIBLE_MIGRATIONS).

-- ---- 1. Vocabulary ------------------------------------------------------------------------
DO $$
DECLARE v_names TEXT[];
BEGIN
    SELECT array_agg(conname) INTO v_names FROM pg_constraint
     WHERE conrelid = 'intake.events'::regclass AND contype = 'c'
       AND pg_get_constraintdef(oid) LIKE '%uploaded%filed_unverified%';
    IF coalesce(array_length(v_names, 1), 0) <> 1 THEN
        RAISE EXCEPTION 'expected one event check on intake.events, found %', v_names;
    END IF;
    EXECUTE format('ALTER TABLE intake.events DROP CONSTRAINT %I', v_names[1]);
    SELECT array_agg(conname) INTO v_names FROM pg_constraint
     WHERE conrelid = 'intake.uploads'::regclass AND contype = 'c'
       AND pg_get_constraintdef(oid) LIKE '%unsupported_file%extraction_error%';
    IF coalesce(array_length(v_names, 1), 0) <> 1 THEN
        RAISE EXCEPTION 'expected one failure code check on intake.uploads, found %', v_names;
    END IF;
    EXECUTE format('ALTER TABLE intake.uploads DROP CONSTRAINT %I', v_names[1]);
END
$$;
ALTER TABLE intake.events ADD CONSTRAINT events_event_known
    CHECK (event IN ('uploaded', 'extracted', 'extraction_failed', 'extraction_retried', 'draft_requested',
                     'draft_cancelled', 'draft_claimed', 'draft_failed', 'proposed', 'decided', 'filed_unverified',
                     'discarded', 'reopened'));
ALTER TABLE intake.uploads ADD CONSTRAINT uploads_failure_code_known
    CHECK (failure_code IN ('unsupported_file', 'encrypted_pdf', 'too_many_pages', 'unreadable', 'too_much_text',
                            'extraction_error', 'discarded'));

-- ---- 2. State ------------------------------------------------------------------------------
-- An extracted upload is discarded when its latest discard/reopen event is 'discarded'.
CREATE FUNCTION intake.is_discarded(p_id UUID) RETURNS BOOLEAN
    LANGUAGE sql STABLE SET search_path = pg_catalog
AS $$
    SELECT COALESCE((SELECT e.event = 'discarded' FROM intake.events e
                      WHERE e.document_id = p_id AND e.event IN ('discarded', 'reopened')
                      ORDER BY e.id DESC LIMIT 1), false)
$$;

-- Same contract as in 007, and a discarded upload is refused too.
CREATE OR REPLACE FUNCTION intake.lock_document(p_id UUID, p_subject_key TEXT, p_expected_source TEXT) RETURNS intake.documents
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
    IF intake.is_discarded(p_id) THEN
        RAISE EXCEPTION 'the upload was discarded; reopen it first' USING ERRCODE = '22023';
    END IF;
    RETURN v_row;
END
$$;

-- Same contract as in 007; the same bytes of a discarded upload reopen it.
CREATE OR REPLACE FUNCTION intake.receive_upload(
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
    v_code   TEXT;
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
        IF intake.is_discarded(v_id) THEN
            INSERT INTO intake.events (document_id, subject_key, event, actor, detail)
            VALUES (v_id, p_subject_key, 'reopened', p_actor, jsonb_build_object('by', 'upload', 'channel', p_channel));
        END IF;
        RETURN QUERY SELECT v_id, v_sha, 'extracted'::text, true;
        RETURN;
    END IF;
    SELECT u.id, u.status, u.failure_code INTO v_id, v_status, v_code FROM intake.uploads u
     WHERE u.subject_key = p_subject_key AND u.sha256 = v_sha;
    IF FOUND THEN
        IF v_code = 'discarded' THEN
            UPDATE intake.uploads u SET status = 'received', failure_code = NULL, finished_at = NULL, attempts = 0
             WHERE u.id = v_id;
            INSERT INTO intake.events (document_id, subject_key, event, actor, detail)
            VALUES (v_id, p_subject_key, 'reopened', p_actor, jsonb_build_object('by', 'upload', 'channel', p_channel));
            PERFORM intake.enqueue_extraction(p_actor);
            v_status := 'received';
        END IF;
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

-- ---- 3. Discard and reopen --------------------------------------------------------------------
-- Take an upload out of the process. Refused for accepted or filed uploads and while its
-- text is being read. Withdraws an open draft request. Idempotent. p_reason (1-500
-- characters) is the person's own note and is kept in the event.
CREATE FUNCTION intake.discard_upload(p_id UUID, p_subject_key TEXT, p_expected_source TEXT, p_reason TEXT,
                                      p_actor TEXT) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, intake
AS $$
DECLARE
    v_doc    intake.documents;
    v_upload intake.uploads;
    v_reason TEXT := btrim(p_reason);
BEGIN
    PERFORM intake.check_actor(p_actor);
    IF v_reason IS NULL OR length(v_reason) NOT BETWEEN 1 AND 500 THEN
        RAISE EXCEPTION 'a reason of 1 to 500 characters is required' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('clinical_filing'));

    SELECT * INTO v_doc FROM intake.documents WHERE id = p_id AND subject_key = p_subject_key FOR UPDATE;
    IF FOUND THEN
        IF EXISTS (SELECT 1 FROM health.document_deletions x WHERE x.document_id = p_id) THEN
            RAISE EXCEPTION 'upload not found' USING ERRCODE = '22023';
        END IF;
        IF v_doc.sha256 IS DISTINCT FROM p_expected_source THEN
            RAISE EXCEPTION 'upload changed' USING ERRCODE = '40001';
        END IF;
        IF EXISTS (SELECT 1 FROM health.accepted_intakes a WHERE a.document_id = p_id) THEN
            RAISE EXCEPTION 'an accepted upload cannot be discarded' USING ERRCODE = '22023';
        END IF;
        IF EXISTS (SELECT 1 FROM health.source_files f WHERE f.subject_key = p_subject_key
                      AND f.path = 'intake/' || v_doc.sha256 || '.' || intake.file_suffix(v_doc.media_type)) THEN
            RAISE EXCEPTION 'the upload is filed as a document; delete that document instead' USING ERRCODE = '22023';
        END IF;
        IF intake.is_discarded(p_id) THEN
            RETURN;
        END IF;
    ELSE
        SELECT * INTO v_upload FROM intake.uploads WHERE id = p_id AND subject_key = p_subject_key FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'upload not found' USING ERRCODE = '22023';
        END IF;
        IF v_upload.sha256 IS DISTINCT FROM p_expected_source THEN
            RAISE EXCEPTION 'upload changed' USING ERRCODE = '40001';
        END IF;
        IF v_upload.failure_code = 'discarded' THEN
            RETURN;
        END IF;
        IF v_upload.status = 'extracting' THEN
            RAISE EXCEPTION 'the text is being read; discard it when that has finished' USING ERRCODE = '22023';
        END IF;
        UPDATE intake.uploads SET status = 'failed', failure_code = 'discarded', finished_at = now() WHERE id = p_id;
    END IF;

    UPDATE intake.draft_requests SET status = 'cancelled', lease_until = NULL, finished_at = now()
     WHERE document_id = p_id AND status IN ('requested', 'claimed');
    INSERT INTO intake.events (document_id, subject_key, event, actor, detail)
    VALUES (p_id, p_subject_key, 'discarded', p_actor, jsonb_build_object('reason', v_reason));
END
$$;

-- Bring a discarded upload back (its text is read again if it was never read).
CREATE FUNCTION intake.reopen_upload(p_id UUID, p_subject_key TEXT, p_actor TEXT) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, intake
AS $$
BEGIN
    PERFORM intake.check_actor(p_actor);
    PERFORM pg_advisory_xact_lock(ops.lock_id('clinical_filing'));
    IF EXISTS (SELECT 1 FROM intake.documents d WHERE d.id = p_id AND d.subject_key = p_subject_key)
       AND intake.is_discarded(p_id)
       AND NOT EXISTS (SELECT 1 FROM health.document_deletions x WHERE x.document_id = p_id) THEN
        NULL;
    ELSIF EXISTS (SELECT 1 FROM intake.uploads u WHERE u.id = p_id AND u.subject_key = p_subject_key
                     AND u.failure_code = 'discarded') THEN
        UPDATE intake.uploads SET status = 'received', failure_code = NULL, finished_at = NULL, attempts = 0
         WHERE id = p_id;
        PERFORM intake.enqueue_extraction(p_actor);
    ELSE
        RAISE EXCEPTION 'only a discarded upload can be reopened' USING ERRCODE = '22023';
    END IF;
    INSERT INTO intake.events (document_id, subject_key, event, actor, detail)
    VALUES (p_id, p_subject_key, 'reopened', p_actor, jsonb_build_object('by', 'reopen'));
END
$$;

-- ---- 4. Grants ----------------------------------------------------------------------------
REVOKE ALL ON FUNCTION intake.is_discarded(UUID), intake.discard_upload(UUID, TEXT, TEXT, TEXT, TEXT),
                       intake.reopen_upload(UUID, TEXT, TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION intake.discard_upload(UUID, TEXT, TEXT, TEXT, TEXT), intake.reopen_upload(UUID, TEXT, TEXT)
  TO health_web_write;
GRANT EXECUTE ON FUNCTION intake.is_discarded(UUID) TO health_web_read;
