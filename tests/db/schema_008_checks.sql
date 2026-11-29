-- Assertion checks for src/db/schema/008_intake_discard.sql. Run as the bootstrap superuser
-- after roles.sql and 001-008. Every check raises on failure (psql ON_ERROR_STOP); all data
-- written here is synthetic and rolled back at the end.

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

\set bytes1 'convert_to(''Synthetic discard one'', ''UTF8'')'
\set bytes2 'convert_to(''Synthetic discard two'', ''UTF8'')'

SELECT pg_temp.assert(has_function_privilege('health_web_write', 'intake.discard_upload(uuid, text, text, text, text)', 'EXECUTE')
                      AND has_function_privilege('health_web_write', 'intake.reopen_upload(uuid, text, text)', 'EXECUTE')
                      AND has_function_privilege('health_web_read', 'intake.is_discarded(uuid)', 'EXECUTE')
                      AND NOT has_function_privilege('health_agent', 'intake.discard_upload(uuid, text, text, text, text)', 'EXECUTE'),
                      'grants');

-- ---- Before extraction: the upload fails with 'discarded'; reopening queues it again ------------
SET ROLE health_web_write;
SELECT document_id AS doc1, sha256 AS sha1 FROM intake.receive_upload('00000000-0000-4000-8000-000000000101', 'default',
       'one.md', 'text/markdown', :bytes1, 'web', 'local:test') \gset
SELECT intake.discard_upload(:'doc1', 'default', :'sha1', '  wrong file  ', 'local:test');
SELECT intake.discard_upload(:'doc1', 'default', :'sha1', 'again', 'local:test');
RESET ROLE;
SELECT pg_temp.assert((SELECT status = 'failed' AND failure_code = 'discarded' FROM intake.uploads WHERE id = :'doc1'),
                      'unread upload discarded');
SELECT pg_temp.assert((SELECT count(*) = 1 AND min(detail->>'reason') = 'wrong file' FROM intake.events
                        WHERE document_id = :'doc1' AND event = 'discarded'), 'one discard event (idempotent)');
SET ROLE health_stats_writer;
SELECT id IS NULL AS nothing FROM intake.claim_extraction('worker:test') \gset
RESET ROLE;
SELECT pg_temp.assert(:'nothing'::boolean, 'the worker skips a discarded upload');
SET ROLE health_web_write;
SELECT status AS again_status, duplicate AS again_dup FROM intake.receive_upload(gen_random_uuid(), 'default', 'one.md',
       'text/markdown', :bytes1, 'web', 'local:test') \gset
RESET ROLE;
SELECT pg_temp.assert(:'again_status' = 'received' AND :'again_dup'::boolean
                      AND (SELECT count(*) FROM intake.events WHERE document_id = :'doc1' AND event = 'reopened') = 1,
                      'uploading the same bytes reopens it');

-- ---- After extraction: event state; actions refused until reopened ----------------------------------
SET ROLE health_stats_writer;
SELECT id AS claimed FROM intake.claim_extraction('worker:test') \gset
SELECT intake.record_extraction(:'claimed', '["Synthetic discard one"]', 'markdown_text', 'worker:test');
SET ROLE health_web_write;
SELECT intake.request_draft('00000000-0000-4000-8000-0000000001a1', :'doc1', 'default', :'sha1', NULL, NULL, 'web', 'local:test');
SELECT intake.discard_upload(:'doc1', 'default', :'sha1', 'a better scan exists', 'local:test');
RESET ROLE;
SELECT pg_temp.assert(intake.is_discarded(:'doc1'), 'discarded');
SELECT pg_temp.assert((SELECT status = 'cancelled' FROM intake.draft_requests WHERE id = '00000000-0000-4000-8000-0000000001a1'),
                      'open draft request withdrawn');
SELECT pg_temp.expect_error('health_web_write',
    format($q$SELECT intake.request_draft(gen_random_uuid(), '%s', 'default', '%s', NULL, NULL, 'web', 'local:test')$q$,
           :'doc1', :'sha1'), '22023', 'no draft request while discarded');
SELECT pg_temp.expect_error('health_web_write',
    format($q$SELECT * FROM intake.file_unverified('%s', 'default', '%s', 'local:test')$q$, :'doc1', :'sha1'),
    '22023', 'no filing while discarded');
SELECT pg_temp.expect_error('health_web_write',
    format($q$SELECT intake.discard_upload('%s', 'default', '%s', 'x', 'local:test')$q$, :'doc1', repeat('0', 64)),
    '40001', 'stale hash');
SET ROLE health_web_write;
SELECT intake.reopen_upload(:'doc1', 'default', 'local:test');
SELECT filed_document_id AS filed FROM intake.file_unverified(:'doc1', 'default', :'sha1', 'local:test') \gset
RESET ROLE;
SELECT pg_temp.assert(NOT intake.is_discarded(:'doc1'), 'reopened');
SELECT pg_temp.expect_error('health_web_write',
    format($q$SELECT intake.discard_upload('%s', 'default', '%s', 'x', 'local:test')$q$, :'doc1', :'sha1'),
    '22023', 'a filed upload cannot be discarded');
SELECT pg_temp.expect_error('health_web_write',
    format($q$SELECT intake.reopen_upload('%s', 'default', 'local:test')$q$, :'doc1'), '22023', 'only discarded uploads reopen');

-- ---- While the text is being read, discarding waits ---------------------------------------------------
SET ROLE health_web_write;
SELECT document_id AS doc2, sha256 AS sha2 FROM intake.receive_upload('00000000-0000-4000-8000-000000000102', 'default',
       'two.md', 'text/markdown', :bytes2, 'web', 'local:test') \gset
SET ROLE health_stats_writer;
SELECT id AS claimed2 FROM intake.claim_extraction('worker:test') \gset
RESET ROLE;
SELECT pg_temp.expect_error('health_web_write',
    format($q$SELECT intake.discard_upload('%s', 'default', '%s', 'x', 'local:test')$q$, :'doc2', :'sha2'),
    '22023', 'not while extracting');

ROLLBACK;

\echo 'ALL 008 CHECKS PASSED'
