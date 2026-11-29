-- Assertion checks for src/db/schema/009_intake_transcriptions.sql. Run as the bootstrap
-- superuser after roles.sql and 001-009. Every check raises on failure (psql ON_ERROR_STOP);
-- all data written here is synthetic and rolled back at the end.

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

\set agent '''agent:hermes'''

-- ---- The intake agent login: drafting only -------------------------------------------------------
SELECT pg_temp.assert(has_function_privilege('health_intake_agent', 'intake.claim_draft(uuid, text)', 'EXECUTE')
                      AND has_function_privilege('health_intake_agent', 'intake.agent_propose(uuid, integer, jsonb, text, text)', 'EXECUTE')
                      AND has_function_privilege('health_intake_agent', 'intake.agent_transcribe(uuid, jsonb, text, text)', 'EXECUTE')
                      AND NOT has_function_privilege('health_intake_agent', 'intake.decide(uuid, text, text, integer, text, text, text, boolean, text)', 'EXECUTE')
                      AND NOT has_function_privilege('health_intake_agent', 'intake.add_proposal(uuid, text, text, integer, jsonb, text, uuid, text)', 'EXECUTE')
                      AND NOT has_function_privilege('health_intake_agent', 'intake.file_unverified(uuid, text, text, text)', 'EXECUTE')
                      AND NOT has_function_privilege('health_intake_agent', 'intake.receive_upload(uuid, text, text, text, bytea, text, text)', 'EXECUTE')
                      AND NOT has_function_privilege('health_intake_agent', 'intake.correct_transcription(uuid, text, text, integer, jsonb, text)', 'EXECUTE')
                      AND has_table_privilege('health_intake_agent', 'intake.documents', 'SELECT')
                      AND NOT has_table_privilege('health_intake_agent', 'intake.documents', 'UPDATE')
                      AND NOT has_table_privilege('health_intake_agent', 'health.documents', 'SELECT')
                      AND NOT has_table_privilege('health_intake_agent', 'health.observations', 'SELECT')
                      AND NOT has_table_privilege('health_intake_agent', 'access.principals', 'SELECT')
                      AND has_function_privilege('health_web_write', 'intake.correct_transcription(uuid, text, text, integer, jsonb, text)', 'EXECUTE')
                      AND NOT has_function_privilege('health_web_write', 'intake.agent_propose(uuid, integer, jsonb, text, text)', 'EXECUTE')
                      AND has_table_privilege('health_web_read', 'intake.transcriptions', 'SELECT'),
                      'grants');

-- ---- A document with a draft request ---------------------------------------------------------------
SET ROLE health_web_write;
SELECT document_id AS doc, sha256 AS sha FROM intake.receive_upload('00000000-0000-4000-8000-000000000201', 'default',
       'scan.md', 'text/markdown', convert_to('T0TAL 3B3,8O', 'UTF8'), 'web', 'local:test') \gset
SET ROLE health_stats_writer;
SELECT id AS claimed FROM intake.claim_extraction('worker:test') \gset
SELECT intake.record_extraction(:'claimed', '["T0TAL 3B3,8O"]', 'markdown_text', 'worker:test');
SET ROLE health_web_write;
SELECT id AS req FROM intake.request_draft('00000000-0000-4000-8000-0000000002a1', :'doc', 'default', :'sha', NULL, NULL,
       'web', 'local:test') \gset
RESET ROLE;

-- ---- Agent: claim, transcribe, propose ----------------------------------------------------------
SELECT pg_temp.expect_error('health_intake_agent',
    format($q$SELECT intake.agent_transcribe('%s', '["Total 383,80"]', 'vision-model', 'agent:hermes')$q$, :'req'),
    '22023', 'transcribing needs a claim');
SET ROLE health_intake_agent;
SELECT id AS claim FROM intake.claim_draft(NULL, :agent) \gset
SELECT intake.agent_transcribe(:'claim', '["Total 383,80"]', 'vision-model', :agent) AS v1 \gset
RESET ROLE;
SELECT pg_temp.assert(:'v1' = '1' AND (SELECT source = 'model_image' AND model = 'vision-model' AND request_id = :'req'
                                         FROM intake.transcriptions WHERE document_id = :'doc' AND version = 1),
                      'transcription version 1 from the image');
SELECT pg_temp.expect_error('health_intake_agent',
    format($q$SELECT intake.agent_transcribe('%s', '["a", "b"]', 'm', 'agent:hermes')$q$, :'req'), '22023',
    'one text per OCR page');
SELECT pg_temp.expect_error('health_intake_agent',
    format($q$SELECT * FROM intake.agent_propose('%s', NULL, '{"title": "x", "transcription_version": 2}', '%s', 'agent:hermes')$q$,
           :'req', repeat('a', 64)), '40001', 'proposal must quote the current transcription');
SET ROLE health_intake_agent;
SELECT revision AS rev FROM intake.agent_propose(:'req', NULL,
       '{"document_type": "pharmacy_receipt", "title": "Receipt", "summary": "", "clarifications": [], "transcription_version": 1}',
       repeat('a', 64), :agent) \gset
RESET ROLE;
SELECT pg_temp.assert(:'rev' = '1' AND (SELECT status = 'proposed' FROM intake.draft_requests WHERE id = :'req'),
                      'agent proposal completes the request');
SELECT pg_temp.expect_error('health_intake_agent',
    format($q$SELECT * FROM intake.agent_propose('%s', 1, '{}', '%s', 'agent:hermes')$q$, :'req', repeat('b', 64)),
    '22023', 'a completed request accepts no more proposals');

-- ---- A person corrects the transcription; the older proposal can no longer be accepted --------------
SELECT pg_temp.expect_error('health_web_write',
    format($q$SELECT intake.correct_transcription('%s', 'default', '%s', NULL, '["Total 383,80 EUR"]', 'local:test')$q$,
           :'doc', :'sha'), '40001', 'correction starts from the current version');
SET ROLE health_web_write;
SELECT intake.correct_transcription(:'doc', 'default', :'sha', 1, '["Total 383,80 EUR"]', 'local:test') AS v2 \gset
RESET ROLE;
SELECT pg_temp.assert(:'v2' = '2' AND intake.latest_transcription(:'doc') = 2
                      AND (SELECT source = 'person' AND model IS NULL FROM intake.transcriptions
                            WHERE document_id = :'doc' AND version = 2), 'person version 2');
SELECT pg_temp.expect_error('health_web_write',
    format($q$SELECT intake.decide('%s', 'default', '%s', 1, '%s', 'accept', 'ok', false, 'local:test')$q$,
           :'doc', :'sha', repeat('a', 64)), '22023', 'stale transcription blocks acceptance');
SET ROLE health_web_write;
SELECT revision AS rev2 FROM intake.add_proposal(:'doc', 'default', :'sha', 1,
       '{"document_type": "pharmacy_receipt", "title": "Receipt", "summary": "", "clarifications": [], "transcription_version": 2}',
       repeat('c', 64), NULL, 'local:test') \gset
SELECT id AS decision FROM intake.decide(:'doc', 'default', :'sha', 2, repeat('c', 64), 'accept', 'checked', false, 'local:test') \gset
RESET ROLE;
SELECT pg_temp.assert((SELECT d.content LIKE '%Page transcription (version 2, written by local:test%Total 383,80 EUR%OCR text%T0TAL 3B3,8O%'
                         FROM health.accepted_intakes a JOIN health.documents d ON d.source_file_id = a.source_file_id
                        WHERE a.document_id = :'doc'), 'filed text holds the transcription and the OCR');
SELECT pg_temp.assert((SELECT array_agg(event ORDER BY id) FROM intake.events WHERE document_id = :'doc')
                      @> ARRAY['transcribed', 'transcribed']::text[], 'transcription events');

ROLLBACK;

\echo 'ALL 009 CHECKS PASSED'
