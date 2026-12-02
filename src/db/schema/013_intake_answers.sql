-- =====================================================================================
-- 013_intake_answers.sql — answers to the open questions of a draft
-- =====================================================================================
-- Runs as health_migrator inside one transaction started by the migration runner.
-- Design: docs/spec/intake.md §6.5.
--
-- 1. intake.draft_answers: the person's answer to each open question (clarification) of the
--    base revision, stored with the revision request that carries them. The question is the
--    clarification text exactly as it stands in the base proposal; the answer is the person's
--    statement (not document evidence).
-- 2. intake.request_revision(): a revision request with answers (and an optional note) in one
--    call; the request itself is made by intake.request_draft (consent, locks, one open request).
--
-- Bundles: intake.draft_answers is a new carried table (TABLE_ADDING_MIGRATIONS); no column of an
-- existing carried table changes.

-- ---- 1. Answers ---------------------------------------------------------------------------------
CREATE TABLE intake.draft_answers (
    request_id  UUID NOT NULL REFERENCES intake.draft_requests (id),
    position    SMALLINT NOT NULL CHECK (position BETWEEN 1 AND 20),
    subject_key TEXT NOT NULL REFERENCES health.subjects,
    question    TEXT NOT NULL CHECK (length(question) BETWEEN 1 AND 500),
    answer      TEXT NOT NULL CHECK (length(answer) BETWEEN 1 AND 1000),
    PRIMARY KEY (request_id, position),
    UNIQUE (request_id, question)
);
COMMENT ON TABLE intake.draft_answers IS 'Answer of the requester to an open question of the base revision (person statement, not evidence)';

-- ---- 2. Revision request with answers --------------------------------------------------------------
-- p_answers: JSON array of {"question": text, "answer": text}; every question must be an open
-- question (clarification) of the base revision, each at most once. At least one answer or a
-- note. Idempotent by id: the same id with the same content returns the stored request.
CREATE FUNCTION intake.request_revision(
    p_id              UUID,
    p_document_id     UUID,
    p_subject_key     TEXT,
    p_expected_source TEXT,
    p_base_revision   INTEGER,
    p_note            TEXT,
    p_answers         JSONB,
    p_channel         TEXT,
    p_actor           TEXT
) RETURNS intake.draft_requests
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, intake
AS $$
DECLARE
    v_row       intake.draft_requests;
    v_existing  BOOLEAN;
    v_questions JSONB;
    v_item      JSONB;
    v_question  TEXT;
    v_answer    TEXT;
    v_clean     JSONB := '[]'::jsonb;
    v_stored    JSONB;
BEGIN
    IF p_base_revision IS NULL THEN
        RAISE EXCEPTION 'answers belong to a revision request' USING ERRCODE = '22023';
    END IF;
    IF p_answers IS NULL OR jsonb_typeof(p_answers) <> 'array' OR jsonb_array_length(p_answers) > 20 THEN
        RAISE EXCEPTION 'answers are a list of at most 20 question/answer pairs' USING ERRCODE = '22023';
    END IF;
    SELECT p.payload->'clarifications' INTO v_questions FROM intake.proposals p
     WHERE p.document_id = p_document_id AND p.revision = p_base_revision AND p.subject_key = p_subject_key;
    IF v_questions IS NULL OR jsonb_typeof(v_questions) <> 'array' THEN
        v_questions := '[]'::jsonb;
    END IF;
    FOR v_item IN SELECT value FROM jsonb_array_elements(p_answers) LOOP
        IF jsonb_typeof(v_item) <> 'object' OR jsonb_typeof(v_item->'question') <> 'string'
           OR jsonb_typeof(v_item->'answer') <> 'string' THEN
            RAISE EXCEPTION 'an answer is {"question": text, "answer": text}' USING ERRCODE = '22023';
        END IF;
        v_question := v_item->>'question';
        v_answer := btrim(v_item->>'answer');
        IF v_answer = '' THEN
            CONTINUE;  -- an empty box is no answer
        END IF;
        IF length(v_answer) > 1000 THEN
            RAISE EXCEPTION 'an answer is limited to 1000 characters' USING ERRCODE = '22023';
        END IF;
        IF NOT v_questions @> jsonb_build_array(v_question) THEN
            RAISE EXCEPTION 'an answer must name an open question of the base revision' USING ERRCODE = '40001';
        END IF;
        IF v_clean @> jsonb_build_array(jsonb_build_object('question', v_question)) THEN
            RAISE EXCEPTION 'a question is answered at most once' USING ERRCODE = '22023';
        END IF;
        v_clean := v_clean || jsonb_build_array(jsonb_build_object('question', v_question, 'answer', v_answer));
    END LOOP;
    IF jsonb_array_length(v_clean) = 0 AND NULLIF(btrim(p_note), '') IS NULL THEN
        RAISE EXCEPTION 'answer a question or write a note' USING ERRCODE = '22023';
    END IF;

    v_existing := EXISTS (SELECT 1 FROM intake.draft_requests r WHERE r.id = p_id);
    v_row := intake.request_draft(p_id, p_document_id, p_subject_key, p_expected_source, p_base_revision, p_note,
                                  p_channel, p_actor);
    IF v_existing THEN
        SELECT COALESCE(jsonb_agg(jsonb_build_object('question', a.question, 'answer', a.answer) ORDER BY a.position),
                        '[]'::jsonb)
          INTO v_stored FROM intake.draft_answers a WHERE a.request_id = p_id;
        IF v_stored <> v_clean THEN
            RAISE EXCEPTION 'request identity conflict' USING ERRCODE = '23505';
        END IF;
        RETURN v_row;
    END IF;
    INSERT INTO intake.draft_answers (request_id, position, subject_key, question, answer)
    SELECT p_id, ordinality, p_subject_key, value->>'question', value->>'answer'
      FROM jsonb_array_elements(v_clean) WITH ORDINALITY;
    RETURN v_row;
END
$$;

-- ---- 3. Grants -------------------------------------------------------------------------------------
REVOKE ALL ON FUNCTION intake.request_revision(UUID, UUID, TEXT, TEXT, INTEGER, TEXT, JSONB, TEXT, TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION intake.request_revision(UUID, UUID, TEXT, TEXT, INTEGER, TEXT, JSONB, TEXT, TEXT)
    TO health_web_write;
GRANT SELECT ON intake.draft_answers TO health_web_read, health_web_write, health_intake_agent;
