-- =====================================================================================
-- 009_intake_transcriptions.sql — page transcriptions read from the image; agent functions
-- =====================================================================================
-- Runs as health_migrator inside one transaction started by the migration runner.
-- Design: docs/spec/intake.md §6.3.
--
-- 1. intake.transcriptions: per upload, versioned page texts next to the OCR: 'model_image'
--    (read from the page image by the agent's model) or 'person' (written or corrected in
--    the web). The OCR (intake.documents.pages) never changes.
-- 2. Event 'transcribed'.
-- 3. Functions: latest_transcription(); correct_transcription() (web); for the intake
--    service login health_intake_agent: agent_transcribe(), agent_propose() (bound to the
--    agent's claimed draft request); add_proposal() refuses a proposal that quotes a
--    transcription version that is no longer current; decide() refuses to accept such a
--    proposal and files the transcription with the document text.
-- 4. Grants: health_intake_agent (roles.sql) reads what drafting needs and writes only through
--    claim_draft, fail_draft, agent_transcribe and agent_propose. It cannot decide or file.
--
-- Bundles: intake.transcriptions is a new carried table (TABLE_ADDING_MIGRATIONS); no
-- column of an existing carried table changes.

-- ---- 1. Transcriptions ----------------------------------------------------------------------
CREATE TABLE intake.transcriptions (
    document_id UUID NOT NULL,
    version     INTEGER NOT NULL CHECK (version > 0),
    subject_key TEXT NOT NULL,
    pages       JSONB NOT NULL
                CHECK (jsonb_typeof(pages) = 'array' AND jsonb_array_length(pages) BETWEEN 1 AND 30
                       AND octet_length(pages::text) <= 2097152),
    source      TEXT NOT NULL CHECK (source IN ('model_image', 'person')),
    model       TEXT CHECK (length(model) BETWEEN 1 AND 200),
    actor       TEXT NOT NULL CHECK (length(actor) BETWEEN 1 AND 320),
    request_id  UUID REFERENCES intake.draft_requests,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (document_id, version),
    FOREIGN KEY (document_id, subject_key) REFERENCES intake.documents (id, subject_key),
    CHECK ((source = 'model_image') = (request_id IS NOT NULL))
);
COMMENT ON TABLE intake.transcriptions IS 'Versioned page texts read from the page image (model) or written by a person; the OCR stays unchanged';

-- ---- 2. Event vocabulary ------------------------------------------------------------------------
ALTER TABLE intake.events DROP CONSTRAINT events_event_known;
ALTER TABLE intake.events ADD CONSTRAINT events_event_known
    CHECK (event IN ('uploaded', 'extracted', 'extraction_failed', 'extraction_retried', 'draft_requested',
                     'draft_cancelled', 'draft_claimed', 'draft_failed', 'proposed', 'decided', 'filed_unverified',
                     'discarded', 'reopened', 'transcribed'));

-- ---- 3. Functions -------------------------------------------------------------------------------
CREATE FUNCTION intake.latest_transcription(p_document_id UUID) RETURNS INTEGER
    LANGUAGE sql STABLE SET search_path = pg_catalog
AS $$
    SELECT max(t.version) FROM intake.transcriptions t WHERE t.document_id = p_document_id
$$;

-- Store a transcription version (internal). Pages: one string per OCR page, each at most
-- 30 000 characters.
CREATE FUNCTION intake.store_transcription(p_doc intake.documents, p_pages JSONB, p_source TEXT, p_model TEXT,
                                           p_request_id UUID, p_actor TEXT) RETURNS INTEGER
    LANGUAGE plpgsql
    SET search_path = pg_catalog, intake
AS $$
DECLARE v_version INTEGER;
BEGIN
    IF p_pages IS NULL OR jsonb_typeof(p_pages) <> 'array'
       OR jsonb_array_length(p_pages) <> jsonb_array_length(p_doc.pages)
       OR EXISTS (SELECT 1 FROM jsonb_array_elements(p_pages) page
                   WHERE jsonb_typeof(page) <> 'string' OR length(page #>> '{}') > 30000) THEN
        RAISE EXCEPTION 'a transcription has one text (at most 30 000 characters) per page' USING ERRCODE = '22023';
    END IF;
    v_version := COALESCE(intake.latest_transcription(p_doc.id), 0) + 1;
    INSERT INTO intake.transcriptions (document_id, version, subject_key, pages, source, model, actor, request_id)
    VALUES (p_doc.id, v_version, p_doc.subject_key, p_pages, p_source, NULLIF(btrim(p_model), ''), p_actor, p_request_id);
    INSERT INTO intake.events (document_id, subject_key, event, actor, detail)
    VALUES (p_doc.id, p_doc.subject_key, 'transcribed', p_actor,
            jsonb_build_object('version', v_version, 'source', p_source, 'pages', jsonb_array_length(p_pages)));
    RETURN v_version;
END
$$;

-- Web: a person writes or corrects the transcription (new version). p_expected_version is
-- the version the person started from (NULL: none).
CREATE FUNCTION intake.correct_transcription(p_document_id UUID, p_subject_key TEXT, p_expected_source TEXT,
                                             p_expected_version INTEGER, p_pages JSONB, p_actor TEXT) RETURNS INTEGER
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, intake
AS $$
DECLARE v_doc intake.documents;
BEGIN
    PERFORM intake.check_actor(p_actor);
    PERFORM pg_advisory_xact_lock(ops.lock_id('clinical_filing'));
    v_doc := intake.lock_document(p_document_id, p_subject_key, p_expected_source);
    IF EXISTS (SELECT 1 FROM health.accepted_intakes a WHERE a.document_id = p_document_id) THEN
        RAISE EXCEPTION 'accepted uploads are immutable' USING ERRCODE = '22023';
    END IF;
    IF intake.latest_transcription(p_document_id) IS DISTINCT FROM p_expected_version THEN
        RAISE EXCEPTION 'the transcription changed meanwhile' USING ERRCODE = '40001';
    END IF;
    RETURN intake.store_transcription(v_doc, p_pages, 'person', NULL, NULL, p_actor);
END
$$;

-- The agent's claimed, unexpired request (locked) and its active upload; 22023 otherwise.
CREATE FUNCTION intake.claimed_request(p_request_id UUID, p_actor TEXT) RETURNS intake.draft_requests
    LANGUAGE plpgsql
    SET search_path = pg_catalog, intake
AS $$
DECLARE v_row intake.draft_requests;
BEGIN
    SELECT * INTO v_row FROM intake.draft_requests WHERE id = p_request_id FOR UPDATE;
    IF NOT FOUND OR v_row.status <> 'claimed' OR v_row.claimed_by <> p_actor OR v_row.lease_until < now() THEN
        RAISE EXCEPTION 'the draft request is not claimed by this actor' USING ERRCODE = '22023';
    END IF;
    RETURN v_row;
END
$$;

-- Agent: the page texts read from the images, for its claimed request.
CREATE FUNCTION intake.agent_transcribe(p_request_id UUID, p_pages JSONB, p_model TEXT, p_actor TEXT) RETURNS INTEGER
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, intake
AS $$
DECLARE
    v_request intake.draft_requests;
    v_doc     intake.documents;
BEGIN
    PERFORM intake.check_actor(p_actor);
    PERFORM pg_advisory_xact_lock(ops.lock_id('clinical_filing'));
    v_request := intake.claimed_request(p_request_id, p_actor);
    SELECT * INTO v_doc FROM intake.documents WHERE id = v_request.document_id;
    v_doc := intake.lock_document(v_doc.id, v_doc.subject_key, v_doc.sha256);
    RETURN intake.store_transcription(v_doc, p_pages, 'model_image', p_model, p_request_id, p_actor);
END
$$;

-- Agent: the proposal for its claimed request (completes it). Same checks as add_proposal.
CREATE FUNCTION intake.agent_propose(p_request_id UUID, p_expected_revision INTEGER, p_payload JSONB, p_sha256 TEXT,
                                     p_actor TEXT) RETURNS TABLE (revision INTEGER, sha256 TEXT, duplicate BOOLEAN)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, intake
AS $$
DECLARE
    v_request intake.draft_requests;
    v_doc     intake.documents;
BEGIN
    PERFORM intake.check_actor(p_actor);
    PERFORM pg_advisory_xact_lock(ops.lock_id('clinical_filing'));
    v_request := intake.claimed_request(p_request_id, p_actor);
    SELECT * INTO v_doc FROM intake.documents d WHERE d.id = v_request.document_id;
    RETURN QUERY SELECT * FROM intake.add_proposal(v_doc.id, v_doc.subject_key, v_doc.sha256, p_expected_revision,
                                                   p_payload, p_sha256, p_request_id, p_actor);
END
$$;

-- Same contract as in 007; a proposal must quote the current transcription version.
CREATE OR REPLACE FUNCTION intake.add_proposal(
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
    IF (p_payload ? 'transcription_version')
       AND (p_payload ->> 'transcription_version')::int IS DISTINCT FROM intake.latest_transcription(p_document_id) THEN
        RAISE EXCEPTION 'the transcription changed; quote the current one' USING ERRCODE = '40001';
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


-- Same contract as in 007/008; refuses to accept a proposal quoting an outdated transcription
-- and files the current transcription with the document text.
CREATE OR REPLACE FUNCTION intake.decide(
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
    IF p_decision = 'accept' AND (v_proposal.payload ? 'transcription_version')
       AND (v_proposal.payload ->> 'transcription_version')::int IS DISTINCT FROM intake.latest_transcription(p_document_id) THEN
        RAISE EXCEPTION 'the transcription was corrected after this revision; write or request a new revision'
            USING ERRCODE = '22023';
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
            || COALESCE((SELECT E'\n\nPage transcription (version ' || t.version || ', '
                                || CASE t.source WHEN 'model_image' THEN 'read from the page image by ' || COALESCE(t.model, 'the agent''s model')
                                                 ELSE 'written by ' || t.actor END
                                || E'; untrusted document content):\n' || intake.pages_text(t.pages, 'Page ')
                           FROM intake.transcriptions t WHERE t.document_id = p_document_id
                          ORDER BY t.version DESC LIMIT 1), '')
            || E'\n\nOCR text of the source pages (untrusted document content):\n'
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


-- is_discarded() reads intake.events; the drafting login may ask the question without reading
-- the history (actors, reasons).
ALTER FUNCTION intake.is_discarded(UUID) SECURITY DEFINER;

-- ---- 4. Grants ------------------------------------------------------------------------------------
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA intake FROM PUBLIC;
-- 007/008 grants on replaced functions are kept; re-state them for clarity.
GRANT EXECUTE ON FUNCTION
    intake.add_proposal(UUID, TEXT, TEXT, INTEGER, JSONB, TEXT, UUID, TEXT),
    intake.decide(UUID, TEXT, TEXT, INTEGER, TEXT, TEXT, TEXT, BOOLEAN, TEXT),
    intake.correct_transcription(UUID, TEXT, TEXT, INTEGER, JSONB, TEXT)
  TO health_web_write;
GRANT EXECUTE ON FUNCTION intake.is_discarded(UUID), intake.latest_transcription(UUID) TO health_web_read;
GRANT SELECT ON intake.transcriptions TO health_web_read, health_web_write;

GRANT USAGE ON SCHEMA intake, health TO health_intake_agent;
GRANT SELECT ON intake.documents, intake.proposals, intake.draft_requests, intake.transcriptions TO health_intake_agent;
GRANT SELECT (document_id) ON health.accepted_intakes, health.document_deletions TO health_intake_agent;
GRANT EXECUTE ON FUNCTION
    intake.claim_draft(UUID, TEXT),
    intake.fail_draft(UUID, TEXT, TEXT),
    intake.agent_transcribe(UUID, JSONB, TEXT, TEXT),
    intake.agent_propose(UUID, INTEGER, JSONB, TEXT, TEXT),
    intake.is_discarded(UUID),
    intake.latest_transcription(UUID)
  TO health_intake_agent;
