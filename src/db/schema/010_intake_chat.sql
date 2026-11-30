-- =====================================================================================
-- 010_intake_chat.sql — Telegram intake: chat links, uploads, review cards and intents
-- =====================================================================================
-- Runs as health_migrator inside one transaction started by the migration runner.
-- Design: docs/spec/intake.md §6.1 (stage 3b).
--
-- 1. access.chat_links: a Telegram user id linked to one subject and the web identity it acts
--    as in the audit (`google:<email>` of an enabled principal, or `local:<name>`). Managed by
--    the operator (CLI, health_web_write). Revoked links are kept.
-- 2. Events: 'draft_consented' (the upload caption asked for a draft) and 'review_choice'.
-- 3. Functions for the intake service (health_intake_agent), every one resolving the chat
--    user through an active link: chat_upload (stores the upload; with consent, a draft
--    request is created once the text is read: record_extraction is replaced), the review
--    card and the review intent (a choice only: a person confirms it in the web app), and
--    agent_request_revision (the agent asks for a revision of a document whose owner already
--    consented to drafting; used in the chat dialog).
--
-- Bundles: access.chat_links is a new table loaded with the access tables
-- (TABLE_ADDING_MIGRATIONS); no column of a carried table changes.

-- ---- 1. Chat links ------------------------------------------------------------------------------
CREATE TABLE access.chat_links (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    platform     TEXT NOT NULL CHECK (platform IN ('telegram')),
    chat_user_id TEXT NOT NULL CHECK (chat_user_id ~ '^[0-9]{1,20}$'),
    subject_key  TEXT NOT NULL REFERENCES health.subjects,
    acts_as      TEXT NOT NULL CHECK (acts_as ~ '^(google:[^@[:space:]]+@[^@[:space:]]+|local:[A-Za-z0-9._-]{1,64})$'),
    created_by   TEXT NOT NULL CHECK (length(created_by) BETWEEN 1 AND 320),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_by   TEXT CHECK (length(revoked_by) BETWEEN 1 AND 320),
    revoked_at   TIMESTAMPTZ,
    CHECK ((revoked_at IS NULL) = (revoked_by IS NULL))
);
COMMENT ON TABLE access.chat_links IS 'Telegram user linked to a subject and the web identity it acts as (revoked links kept)';
CREATE UNIQUE INDEX chat_links_active ON access.chat_links (platform, chat_user_id) WHERE revoked_at IS NULL;

CREATE FUNCTION access.link_chat(p_platform TEXT, p_chat_user_id TEXT, p_subject_key TEXT, p_acts_as TEXT,
                                 p_actor TEXT) RETURNS access.chat_links
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, access
AS $$
DECLARE v_row access.chat_links;
BEGIN
    IF p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320 THEN
        RAISE EXCEPTION 'invalid actor' USING ERRCODE = '22023';
    END IF;
    IF p_acts_as LIKE 'google:%' AND NOT EXISTS (
            SELECT 1 FROM access.principals p WHERE p.auth_method = 'google' AND p.identity = substr(p_acts_as, 8)
               AND p.enabled AND p.role IN ('admin', 'user') AND (p.subject_key IS NULL OR p.subject_key = p_subject_key)) THEN
        RAISE EXCEPTION 'acts_as must be an enabled user or admin principal of this subject' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('subjects'));
    UPDATE access.chat_links SET revoked_at = now(), revoked_by = p_actor
     WHERE platform = p_platform AND chat_user_id = p_chat_user_id AND revoked_at IS NULL;
    INSERT INTO access.chat_links (platform, chat_user_id, subject_key, acts_as, created_by)
    VALUES (p_platform, p_chat_user_id, p_subject_key, p_acts_as, p_actor)
    RETURNING * INTO v_row;
    RETURN v_row;
END
$$;

CREATE FUNCTION access.unlink_chat(p_platform TEXT, p_chat_user_id TEXT, p_actor TEXT) RETURNS BOOLEAN
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, access
AS $$
BEGIN
    IF p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320 THEN
        RAISE EXCEPTION 'invalid actor' USING ERRCODE = '22023';
    END IF;
    UPDATE access.chat_links SET revoked_at = now(), revoked_by = p_actor
     WHERE platform = p_platform AND chat_user_id = p_chat_user_id AND revoked_at IS NULL;
    RETURN FOUND;
END
$$;

-- ---- 2. Events ---------------------------------------------------------------------------------
ALTER TABLE intake.events DROP CONSTRAINT events_event_known;
ALTER TABLE intake.events ADD CONSTRAINT events_event_known
    CHECK (event IN ('uploaded', 'extracted', 'extraction_failed', 'extraction_retried', 'draft_requested',
                     'draft_cancelled', 'draft_claimed', 'draft_failed', 'proposed', 'decided', 'filed_unverified',
                     'discarded', 'reopened', 'transcribed', 'draft_consented', 'review_choice'));

-- ---- 3. Functions --------------------------------------------------------------------------------
-- The active link of a Telegram user: (subject_key, acts_as); 22023 when there is none or the
-- linked Google principal is no longer an enabled user or admin of that subject.
CREATE FUNCTION intake.chat_identity(p_chat_user_id TEXT, OUT subject_key TEXT, OUT acts_as TEXT)
    LANGUAGE plpgsql STABLE
    SET search_path = pg_catalog, intake
AS $$
BEGIN
    SELECT l.subject_key, l.acts_as INTO subject_key, acts_as FROM access.chat_links l
     WHERE l.platform = 'telegram' AND l.chat_user_id = p_chat_user_id AND l.revoked_at IS NULL;
    IF NOT FOUND OR (acts_as LIKE 'google:%' AND NOT EXISTS (
            SELECT 1 FROM access.principals p WHERE p.auth_method = 'google' AND p.identity = substr(acts_as, 8)
               AND p.enabled AND p.role IN ('admin', 'user')
               AND (p.subject_key IS NULL OR p.subject_key = chat_identity.subject_key))) THEN
        RAISE EXCEPTION 'this Telegram user is not linked to Health Assist' USING ERRCODE = '22023';
    END IF;
END
$$;

-- Create a draft request for an extracted upload whose uploader consented in the chat (no
-- open request, not accepted, not discarded). Internal.
CREATE FUNCTION intake.request_consented_draft(p_document_id UUID) RETURNS void
    LANGUAGE plpgsql
    SET search_path = pg_catalog, intake
AS $$
DECLARE v_consent intake.events;
BEGIN
    SELECT * INTO v_consent FROM intake.events e WHERE e.document_id = p_document_id AND e.event = 'draft_consented'
     ORDER BY e.id DESC LIMIT 1;
    IF NOT FOUND OR intake.is_discarded(p_document_id)
       OR EXISTS (SELECT 1 FROM health.accepted_intakes a WHERE a.document_id = p_document_id)
       OR EXISTS (SELECT 1 FROM intake.draft_requests r WHERE r.document_id = p_document_id
                     AND (r.status IN ('requested', 'claimed') OR r.created_at >= v_consent.created_at))
       OR EXISTS (SELECT 1 FROM intake.proposals p WHERE p.document_id = p_document_id) THEN
        RETURN;
    END IF;
    INSERT INTO intake.draft_requests (id, document_id, subject_key, base_revision, note, requested_by, channel, consent_at)
    VALUES (gen_random_uuid(), p_document_id, v_consent.subject_key, NULL, NULL, v_consent.actor, 'telegram',
            v_consent.created_at);
    INSERT INTO intake.events (document_id, subject_key, event, actor, detail)
    VALUES (p_document_id, v_consent.subject_key, 'draft_requested', v_consent.actor,
            jsonb_build_object('channel', 'telegram', 'from', 'upload caption'));
END
$$;

-- Telegram upload for a linked user. With p_consent (the consent caption) a draft request is
-- created as soon as the text is read. Same contract as receive_upload otherwise.
CREATE FUNCTION intake.chat_upload(p_chat_user_id TEXT, p_id UUID, p_filename TEXT, p_media_type TEXT,
                                   p_original BYTEA, p_consent BOOLEAN)
    RETURNS TABLE (document_id UUID, sha256 TEXT, status TEXT, duplicate BOOLEAN, subject_key TEXT)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, intake
AS $$
DECLARE
    v_who RECORD;
    v_up  RECORD;
BEGIN
    SELECT * INTO v_who FROM intake.chat_identity(p_chat_user_id);
    SELECT * INTO v_up FROM intake.receive_upload(p_id, v_who.subject_key, p_filename, p_media_type, p_original,
                                                  'telegram', v_who.acts_as);
    IF COALESCE(p_consent, false) THEN
        INSERT INTO intake.events (document_id, subject_key, event, actor, detail)
        VALUES (v_up.document_id, v_who.subject_key, 'draft_consented', v_who.acts_as,
                jsonb_build_object('channel', 'telegram'));
        IF v_up.status = 'extracted' THEN
            PERFORM intake.request_consented_draft(v_up.document_id);
        END IF;
    END IF;
    RETURN QUERY SELECT v_up.document_id, v_up.sha256, v_up.status, v_up.duplicate, v_who.subject_key;
END
$$;

-- Same contract as in 007; afterwards a consented chat upload gets its draft request.
CREATE OR REPLACE FUNCTION intake.record_extraction(p_id UUID, p_pages JSONB, p_method TEXT, p_actor TEXT) RETURNS void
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
    PERFORM intake.request_consented_draft(p_id);
END
$$;

-- The latest revision of a linked user's upload as a review card (valid 30 minutes).
CREATE FUNCTION intake.create_review_card(p_chat_user_id TEXT, p_document_id UUID)
    RETURNS TABLE (card_id UUID, document_id UUID, revision INTEGER, source_sha256 TEXT, proposal_sha256 TEXT,
                   payload JSONB, filename TEXT, expires_at TIMESTAMPTZ)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, intake
AS $$
DECLARE
    v_who  RECORD;
    v_doc  intake.documents;
    v_prop intake.proposals;
    v_card intake.review_cards;
BEGIN
    SELECT * INTO v_who FROM intake.chat_identity(p_chat_user_id);
    SELECT * INTO v_doc FROM intake.documents d WHERE d.id = p_document_id AND d.subject_key = v_who.subject_key;
    IF NOT FOUND OR intake.is_discarded(p_document_id)
       OR EXISTS (SELECT 1 FROM health.document_deletions x WHERE x.document_id = p_document_id) THEN
        RAISE EXCEPTION 'upload not found' USING ERRCODE = '22023';
    END IF;
    IF EXISTS (SELECT 1 FROM health.accepted_intakes a WHERE a.document_id = p_document_id) THEN
        RAISE EXCEPTION 'this upload is already accepted' USING ERRCODE = '22023';
    END IF;
    SELECT * INTO v_prop FROM intake.proposals p WHERE p.document_id = p_document_id ORDER BY p.revision DESC LIMIT 1;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'there is no draft to review yet' USING ERRCODE = '22023';
    END IF;
    INSERT INTO intake.review_cards (id, document_id, revision, subject_key, source_sha256, proposal_sha256, telegram_user_id)
    VALUES (gen_random_uuid(), p_document_id, v_prop.revision, v_who.subject_key, v_doc.sha256, v_prop.sha256, p_chat_user_id)
    RETURNING * INTO v_card;
    RETURN QUERY SELECT v_card.id, p_document_id, v_prop.revision, v_doc.sha256, v_prop.sha256, v_prop.payload,
                        v_doc.filename, v_card.expires_at;
END
$$;

-- A Telegram Accept/Reject on a card: recorded as a choice for the card's exact revision.
-- Nothing is decided here: a person confirms (or not) in the web app. Idempotent per card.
CREATE FUNCTION intake.record_review_intent(p_chat_user_id TEXT, p_card_id UUID, p_choice TEXT)
    RETURNS TABLE (document_id UUID, revision INTEGER, choice TEXT, duplicate BOOLEAN)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, intake
AS $$
DECLARE
    v_who    RECORD;
    v_card   intake.review_cards;
    v_latest intake.proposals;
    v_intent intake.review_intents;
BEGIN
    IF p_choice IS NULL OR p_choice NOT IN ('accept', 'reject') THEN
        RAISE EXCEPTION 'invalid choice' USING ERRCODE = '22023';
    END IF;
    SELECT * INTO v_who FROM intake.chat_identity(p_chat_user_id);
    SELECT * INTO v_card FROM intake.review_cards c WHERE c.id = p_card_id;
    IF NOT FOUND OR v_card.telegram_user_id <> p_chat_user_id OR v_card.subject_key <> v_who.subject_key THEN
        RAISE EXCEPTION 'this review card is not yours' USING ERRCODE = '22023';
    END IF;
    SELECT * INTO v_intent FROM intake.review_intents i WHERE i.card_id = p_card_id;
    IF FOUND THEN
        RETURN QUERY SELECT v_card.document_id, v_card.revision, v_intent.choice, true;
        RETURN;
    END IF;
    IF v_card.expires_at < now() THEN
        RAISE EXCEPTION 'the review card expired; open it again with /intake_review' USING ERRCODE = '22023';
    END IF;
    SELECT * INTO v_latest FROM intake.proposals p WHERE p.document_id = v_card.document_id ORDER BY p.revision DESC LIMIT 1;
    IF v_latest.revision <> v_card.revision OR v_latest.sha256 <> v_card.proposal_sha256
       OR EXISTS (SELECT 1 FROM health.accepted_intakes a WHERE a.document_id = v_card.document_id) THEN
        RAISE EXCEPTION 'the draft changed since this card was shown; open it again with /intake_review' USING ERRCODE = '40001';
    END IF;
    INSERT INTO intake.review_intents (card_id, subject_key, choice, telegram_user_id)
    VALUES (p_card_id, v_card.subject_key, p_choice, p_chat_user_id);
    INSERT INTO intake.events (document_id, subject_key, event, revision, actor, detail)
    VALUES (v_card.document_id, v_card.subject_key, 'review_choice', v_card.revision, v_who.acts_as,
            jsonb_build_object('choice', p_choice, 'channel', 'telegram', 'card_id', p_card_id));
    RETURN QUERY SELECT v_card.document_id, v_card.revision, p_choice, false;
END
$$;

-- Agent (chat dialog): ask for a revision of the latest proposal of a document whose owner
-- already consented to drafting (an earlier draft request exists), with the person's note.
CREATE FUNCTION intake.agent_request_revision(p_document_id UUID, p_note TEXT, p_actor TEXT) RETURNS intake.draft_requests
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, intake
AS $$
DECLARE
    v_first  intake.draft_requests;
    v_doc    intake.documents;
    v_latest INTEGER;
    v_row    intake.draft_requests;
    v_note   TEXT := NULLIF(btrim(p_note), '');
BEGIN
    PERFORM intake.check_actor(p_actor);
    IF v_note IS NULL OR length(v_note) > 1000 THEN
        RAISE EXCEPTION 'a note of 1 to 1000 characters is required' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('clinical_filing'));
    SELECT * INTO v_first FROM intake.draft_requests r WHERE r.document_id = p_document_id ORDER BY r.created_at LIMIT 1;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'nobody asked for a draft of this upload; ask in the web app' USING ERRCODE = '22023';
    END IF;
    SELECT * INTO v_doc FROM intake.documents d WHERE d.id = p_document_id;
    v_doc := intake.lock_document(v_doc.id, v_doc.subject_key, v_doc.sha256);
    IF EXISTS (SELECT 1 FROM health.accepted_intakes a WHERE a.document_id = p_document_id) THEN
        RAISE EXCEPTION 'accepted uploads are immutable' USING ERRCODE = '22023';
    END IF;
    IF EXISTS (SELECT 1 FROM intake.draft_requests r WHERE r.document_id = p_document_id
                  AND r.status IN ('requested', 'claimed')) THEN
        RAISE EXCEPTION 'a draft request is already open for this upload' USING ERRCODE = '23505';
    END IF;
    SELECT max(p.revision) INTO v_latest FROM intake.proposals p WHERE p.document_id = p_document_id;
    INSERT INTO intake.draft_requests (id, document_id, subject_key, base_revision, note, requested_by, channel, consent_at)
    VALUES (gen_random_uuid(), p_document_id, v_doc.subject_key, v_latest, v_note, p_actor, 'telegram', v_first.consent_at)
    RETURNING * INTO v_row;
    INSERT INTO intake.events (document_id, subject_key, event, revision, actor, detail)
    VALUES (p_document_id, v_doc.subject_key, 'draft_requested', v_latest, p_actor,
            jsonb_build_object('request_id', v_row.id, 'channel', 'telegram', 'from', 'chat'));
    RETURN v_row;
END
$$;

-- ---- 4. Grants ----------------------------------------------------------------------------------
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA intake, access FROM PUBLIC;
-- Grants on the replaced record_extraction (stats writer) are kept; re-stated for clarity.
GRANT EXECUTE ON FUNCTION intake.record_extraction(UUID, JSONB, TEXT, TEXT) TO health_stats_writer;
GRANT EXECUTE ON FUNCTION access.link_chat(TEXT, TEXT, TEXT, TEXT, TEXT), access.unlink_chat(TEXT, TEXT, TEXT)
  TO health_web_write;
GRANT SELECT ON access.chat_links TO health_web_read, health_web_write;
GRANT EXECUTE ON FUNCTION
    intake.chat_upload(TEXT, UUID, TEXT, TEXT, BYTEA, BOOLEAN),
    intake.create_review_card(TEXT, UUID),
    intake.record_review_intent(TEXT, UUID, TEXT),
    intake.agent_request_revision(UUID, TEXT, TEXT)
  TO health_intake_agent;
