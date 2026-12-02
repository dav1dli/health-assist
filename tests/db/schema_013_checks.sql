-- Assertion checks for src/db/schema/013_intake_answers.sql. Run as the bootstrap superuser after
-- roles.sql and 001-013. Every check raises on failure (psql ON_ERROR_STOP); all data written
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

SELECT pg_temp.assert(
    has_function_privilege('health_web_write', 'intake.request_revision(uuid, uuid, text, text, integer, text, jsonb, text, text)', 'EXECUTE')
    AND NOT has_function_privilege('health_intake_agent', 'intake.request_revision(uuid, uuid, text, text, integer, text, jsonb, text, text)', 'EXECUTE')
    AND NOT has_function_privilege('health_web_read', 'intake.request_revision(uuid, uuid, text, text, integer, text, jsonb, text, text)', 'EXECUTE')
    AND NOT has_table_privilege('health_web_write', 'intake.draft_answers', 'INSERT')
    AND has_table_privilege('health_web_read', 'intake.draft_answers', 'SELECT')
    AND has_table_privilege('health_intake_agent', 'intake.draft_answers', 'SELECT'), 'grants');

-- ---- An extracted upload with a revision holding two open questions -----------------------------------
SET ROLE health_web_write;
SELECT document_id AS doc, sha256 AS sha FROM intake.receive_upload(gen_random_uuid(), 'default', 'answers.md', 'text/markdown',
       convert_to('Synthetic answers upload', 'UTF8'), 'web', 'local:test') \gset
RESET ROLE;
SET ROLE health_stats_writer;
SELECT id AS claimed FROM intake.claim_extraction('worker:test') \gset
SELECT intake.record_extraction(:'claimed', '["Synthetic answers upload"]', 'markdown_text', 'worker:test');
RESET ROLE;
SET ROLE health_web_write;
SELECT revision AS rev FROM intake.add_proposal(:'doc', 'default', :'sha', NULL,
       '{"document_type": "other", "title": "A", "summary": "", "clarifications": ["Which date?", "Which unit?"]}',
       repeat('c', 64), NULL, 'local:test') \gset
RESET ROLE;

-- ---- Refusals ------------------------------------------------------------------------------------------
SELECT pg_temp.expect_error('health_web_write', format($q$SELECT * FROM intake.request_revision(gen_random_uuid(), '%s', 'default', '%s',
    1, NULL, '[{"question": "Not asked?", "answer": "x"}]', 'web', 'local:test')$q$, :'doc', :'sha'), '40001', 'unknown question');
SELECT pg_temp.expect_error('health_web_write', format($q$SELECT * FROM intake.request_revision(gen_random_uuid(), '%s', 'default', '%s',
    1, NULL, '[{"question": "Which date?", "answer": "  "}]', 'web', 'local:test')$q$, :'doc', :'sha'), '22023', 'nothing answered, no note');
SELECT pg_temp.expect_error('health_web_write', format($q$SELECT * FROM intake.request_revision(gen_random_uuid(), '%s', 'default', '%s',
    1, NULL, '[{"question": "Which date?", "answer": "a"}, {"question": "Which date?", "answer": "b"}]', 'web', 'local:test')$q$,
    :'doc', :'sha'), '22023', 'a question twice');
SELECT pg_temp.expect_error('health_web_write', format($q$SELECT * FROM intake.request_revision(gen_random_uuid(), '%s', 'default', '%s',
    NULL, NULL, '[{"question": "Which date?", "answer": "a"}]', 'web', 'local:test')$q$, :'doc', :'sha'), '22023', 'needs a base revision');
SELECT pg_temp.expect_error('health_web_write', format($q$SELECT * FROM intake.request_revision(gen_random_uuid(), '%s', 'default', '%s',
    1, NULL, '{"question": "Which date?"}', 'web', 'local:test')$q$, :'doc', :'sha'), '22023', 'answers are a list');

-- ---- A request with answers; idempotent by id ------------------------------------------------------------
SET ROLE health_web_write;
SELECT id AS req, base_revision AS base FROM intake.request_revision('00000000-0000-4000-8000-000000001301', :'doc', 'default', :'sha', 1,
       'also check page 1', '[{"question": "Which unit?", "answer": " mg/dL "}, {"question": "Which date?", "answer": ""}]',
       'web', 'local:test') \gset
SELECT id AS again FROM intake.request_revision('00000000-0000-4000-8000-000000001301', :'doc', 'default', :'sha', 1,
       'also check page 1', '[{"question": "Which unit?", "answer": "mg/dL"}]', 'web', 'local:test') \gset
RESET ROLE;
SELECT pg_temp.assert(:'base' = '1' AND :'again' = :'req', 'request stored, repeat returns it');
SELECT pg_temp.assert((SELECT count(*) = 1 AND min(question) = 'Which unit?' AND min(answer) = 'mg/dL' AND min(position) = 1
                         AND min(subject_key) = 'default' FROM intake.draft_answers WHERE request_id = :'req'),
                      'only the non-empty answer, trimmed');
SELECT pg_temp.assert((SELECT status = 'requested' AND note = 'also check page 1' FROM intake.draft_requests WHERE id = :'req'),
                      'an ordinary open request');
SELECT pg_temp.expect_error('health_web_write', format($q$SELECT * FROM intake.request_revision('00000000-0000-4000-8000-000000001301',
    '%s', 'default', '%s', 1, 'also check page 1', '[{"question": "Which unit?", "answer": "mmol/L"}]', 'web', 'local:test')$q$,
    :'doc', :'sha'), '23505', 'same id, other answers');

-- ---- The agent reads the answers with its claim --------------------------------------------------------------
SET ROLE health_intake_agent;
SELECT id AS claimed_req FROM intake.claim_draft(NULL, 'agent:hermes') \gset
SELECT answer AS seen FROM intake.draft_answers WHERE request_id = :'claimed_req' \gset
RESET ROLE;
SELECT pg_temp.assert(:'claimed_req' = :'req' AND :'seen' = 'mg/dL', 'agent sees the answers');

ROLLBACK;

\echo 'ALL 013 CHECKS PASSED'
