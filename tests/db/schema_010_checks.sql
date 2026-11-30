-- Assertion checks for src/db/schema/010_intake_chat.sql. Run as the bootstrap superuser after
-- roles.sql and 001-010. Every check raises on failure (psql ON_ERROR_STOP); all data written
-- here is synthetic and rolled back at the end.

\set QUIET on
\o /dev/null
SET client_min_messages = notice;
BEGIN;

CREATE FUNCTION pg_temp.assert(p_ok BOOLEAN, p_label TEXT) RETURNS void
    LANGUAGE plpgsql AS $$
BEGIN
    IF p_ok IS NOT TRUE THEN
        RAISE EXCEPTION 'CHECK FAILED [%]', p_label;
    END IF;
END $$;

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
    IF v_state IS DISTINCT FROM p_state THEN
        RAISE EXCEPTION 'CHECK FAILED [%]: expected SQLSTATE %, got %', p_label, p_state, coalesce(v_state, 'success');
    END IF;
END $$;

SELECT pg_temp.assert(has_function_privilege('health_web_write', 'access.link_chat(text, text, text, text, text)', 'EXECUTE')
                      AND NOT has_function_privilege('health_intake_agent', 'access.link_chat(text, text, text, text, text)', 'EXECUTE')
                      AND has_function_privilege('health_intake_agent', 'intake.chat_upload(text, uuid, text, text, bytea, boolean)', 'EXECUTE')
                      AND has_function_privilege('health_intake_agent', 'intake.record_review_intent(text, uuid, text)', 'EXECUTE')
                      AND NOT has_function_privilege('health_intake_agent', 'intake.receive_upload(uuid, text, text, text, bytea, text, text)', 'EXECUTE')
                      AND NOT has_function_privilege('health_intake_agent', 'intake.decide(uuid, text, text, integer, text, text, text, boolean, text)', 'EXECUTE')
                      AND NOT has_table_privilege('health_intake_agent', 'access.chat_links', 'SELECT')
                      AND has_table_privilege('health_web_read', 'access.chat_links', 'SELECT'),
                      'grants');

-- ---- Links -------------------------------------------------------------------------------------------
SELECT pg_temp.expect_error('health_intake_agent',
    $q$SELECT * FROM intake.chat_upload('111111111', gen_random_uuid(), 'a.md', 'text/markdown', '\x41'::bytea, false)$q$,
    '22023', 'unlinked chat user');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT access.link_chat('telegram', '111111111', 'default', 'google:nobody@example.com', 'local:test')$q$,
    '22023', 'acts_as must be an enabled principal');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT access.link_chat('telegram', 'not-a-number', 'default', 'local:admin', 'local:test')$q$,
    '23514', 'telegram ids are numeric');
SET ROLE health_web_write;
SELECT id AS link1 FROM access.link_chat('telegram', '111111111', 'default', 'local:admin', 'local:test') \gset
SELECT id AS link2 FROM access.link_chat('telegram', '111111111', 'default', 'local:admin', 'local:test') \gset
RESET ROLE;
SELECT pg_temp.assert((SELECT count(*) FROM access.chat_links WHERE chat_user_id = '111111111' AND revoked_at IS NULL) = 1
                      AND (SELECT revoked_by = 'local:test' FROM access.chat_links WHERE id = :link1), 'relinking revokes the old link');

-- ---- Upload with consent: the draft request appears once the text is read ---------------------------
SET ROLE health_intake_agent;
SELECT document_id AS doc, sha256 AS sha, subject_key AS subj FROM intake.chat_upload('111111111',
       '00000000-0000-4000-8000-000000000301', 'chat.md', 'text/markdown', convert_to('Synthetic chat upload', 'UTF8'), true) \gset
RESET ROLE;
SELECT pg_temp.assert(:'subj' = 'default' AND (SELECT channel = 'telegram' AND uploaded_by = 'local:admin'
                                                 FROM intake.uploads WHERE id = :'doc'), 'upload via the link');
SELECT pg_temp.assert(NOT EXISTS (SELECT 1 FROM intake.draft_requests WHERE document_id = :'doc'), 'no request before extraction');
SET ROLE health_stats_writer;
SELECT id AS claimed FROM intake.claim_extraction('worker:test') \gset
SELECT intake.record_extraction(:'claimed', '["Synthetic chat upload"]', 'markdown_text', 'worker:test');
RESET ROLE;
SELECT pg_temp.assert((SELECT status = 'requested' AND channel = 'telegram' AND requested_by = 'local:admin'
                         FROM intake.draft_requests WHERE document_id = :'doc'), 'consented draft request created');

-- ---- Agent drafts; review card and intent; nothing is decided -------------------------------------------
SET ROLE health_intake_agent;
SELECT id AS req FROM intake.claim_draft(NULL, 'agent:hermes') \gset
SELECT revision AS rev FROM intake.agent_propose(:'req', NULL, '{"document_type": "other", "title": "Chat", "summary": "", "clarifications": []}',
       repeat('a', 64), 'agent:hermes') \gset
SELECT card_id AS card, revision AS card_rev FROM intake.create_review_card('111111111', :'doc') \gset
RESET ROLE;
SELECT pg_temp.expect_error('health_intake_agent',
    format($q$SELECT * FROM intake.record_review_intent('222222222', '%s', 'accept')$q$, :'card'), '22023', 'another user');
SET ROLE health_intake_agent;
SELECT choice AS c1, duplicate AS d1 FROM intake.record_review_intent('111111111', :'card', 'accept') \gset
SELECT choice AS c2, duplicate AS d2 FROM intake.record_review_intent('111111111', :'card', 'reject') \gset
RESET ROLE;
SELECT pg_temp.assert(:'card_rev' = '1' AND :'c1' = 'accept' AND NOT :'d1'::boolean AND :'c2' = 'accept' AND :'d2'::boolean,
                      'one choice per card');
SELECT pg_temp.assert(NOT EXISTS (SELECT 1 FROM intake.decisions WHERE document_id = :'doc')
                      AND NOT EXISTS (SELECT 1 FROM health.accepted_intakes WHERE document_id = :'doc'), 'a choice decides nothing');

-- ---- Revision from the chat dialog; a stale card is refused ------------------------------------------------
SET ROLE health_intake_agent;
SELECT card_id AS card2 FROM intake.create_review_card('111111111', :'doc') \gset
SELECT base_revision AS base FROM intake.agent_request_revision(:'doc', 'the date is the sale date', 'agent:hermes') \gset
SELECT id AS req2 FROM intake.claim_draft(NULL, 'agent:hermes') \gset
SELECT revision AS rev2 FROM intake.agent_propose(:'req2', 1, '{"document_type": "other", "title": "Chat 2", "summary": "", "clarifications": []}',
       repeat('b', 64), 'agent:hermes') \gset
RESET ROLE;
SELECT pg_temp.assert(:'base' = '1' AND :'rev2' = '2', 'chat revision');
SELECT pg_temp.expect_error('health_intake_agent',
    format($q$SELECT * FROM intake.record_review_intent('111111111', '%s', 'accept')$q$, :'card2'), '40001', 'stale card');
SET ROLE health_web_write;
SELECT document_id AS doc_b FROM intake.receive_upload(gen_random_uuid(), 'default', 'web.md', 'text/markdown',
       convert_to('Synthetic web upload', 'UTF8'), 'web', 'local:test') \gset
RESET ROLE;
SELECT pg_temp.expect_error('health_intake_agent',
    format($q$SELECT * FROM intake.agent_request_revision('%s', 'x', 'agent:hermes')$q$, :'doc_b'), '22023',
    'the agent cannot start drafting without consent');

-- ---- Unlinking stops everything ------------------------------------------------------------------------------
SET ROLE health_web_write;
SELECT access.unlink_chat('telegram', '111111111', 'local:test') AS unlinked \gset
RESET ROLE;
SELECT pg_temp.expect_error('health_intake_agent',
    format($q$SELECT * FROM intake.create_review_card('111111111', '%s')$q$, :'doc'), '22023', 'unlinked user');

ROLLBACK;

\echo 'ALL 010 CHECKS PASSED'
