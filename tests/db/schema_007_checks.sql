-- Assertion checks for src/db/schema/007_intake_write.sql. Run as the bootstrap superuser
-- after roles.sql and 001-007. Every check raises on failure (psql ON_ERROR_STOP); all data
-- written here is synthetic and rolled back at the end. Actions run as the login that uses
-- them in production (SET ROLE), so the grants are exercised too.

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

-- A synthetic proposal: one lab line, one medication, a pharmacy sale with one item, one clarification.
\set payload '{"document_type": "laboratory", "title": "Synthetic panel", "summary": "", "document_date": "2024-03-04", "patient_name": null, "medications": [{"page": 1, "source_text": "Examplol 5 mg", "uncertainties": [], "drug_name": "Examplol", "strength": "5 mg", "formulation": null, "dose": null, "route": null, "schedule_text": null, "start_date": "2024-03-04", "end_date": null, "indication_text": null, "indication_source": "not_documented"}], "pharmacy": {"page": 1, "source_text": "Total 12.50 EUR", "uncertainties": [], "sale_date": "2024-03-05", "pharmacy_name": null, "currency": "EUR", "currency_source": "explicit_document", "total_price": "12.50", "items": [{"page": 1, "source_text": "Examplol 12.50", "uncertainties": [], "product_name": "Examplol", "quantity": "1", "unit_price": null, "line_total": "12.50"}]}, "laboratories": [{"page": 1, "source_text": "Synthetic marker 4.2 mmol/L", "uncertainties": [], "test_name": "Synthetic marker", "collection_date": "2024-03-04", "result_text": "<4.2", "unit": "mmol/L", "reference_text": null}], "clarifications": ["Is the date the collection date?"], "extraction_model": "human_form"}'
\set hash1 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
\set hash2 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'

-- ---- Objects and grants -----------------------------------------------------------------------
SELECT pg_temp.assert(to_regclass('intake.uploads') IS NOT NULL AND to_regclass('intake.draft_requests') IS NOT NULL
                      AND to_regclass('intake.events') IS NOT NULL, 'new tables');
SELECT pg_temp.assert(has_table_privilege('health_web_read', 'intake.uploads', 'SELECT')
                      AND has_table_privilege('health_web_read', 'intake.draft_requests', 'SELECT')
                      AND has_table_privilege('health_web_read', 'intake.events', 'SELECT')
                      AND NOT has_table_privilege('health_web_write', 'intake.uploads', 'INSERT')
                      AND NOT has_table_privilege('health_web_write', 'intake.draft_requests', 'UPDATE')
                      AND NOT has_table_privilege('health_agent', 'intake.uploads', 'SELECT')
                      AND NOT has_table_privilege('health_agent', 'intake.draft_requests', 'SELECT'),
                      'table grants');
SELECT pg_temp.assert(has_function_privilege('health_web_write', 'intake.decide(uuid, text, text, integer, text, text, text, boolean, text)', 'EXECUTE')
                      AND has_function_privilege('health_web_write', 'intake.receive_upload(uuid, text, text, text, bytea, text, text)', 'EXECUTE')
                      AND NOT has_function_privilege('health_web_write', 'intake.claim_extraction(text)', 'EXECUTE')
                      AND NOT has_function_privilege('health_web_write', 'intake.claim_draft(uuid, text)', 'EXECUTE')
                      AND has_function_privilege('health_stats_writer', 'intake.record_extraction(uuid, jsonb, text, text)', 'EXECUTE')
                      AND NOT has_function_privilege('health_stats_writer', 'intake.decide(uuid, text, text, integer, text, text, text, boolean, text)', 'EXECUTE')
                      AND NOT has_function_privilege('health_agent', 'intake.add_proposal(uuid, text, text, integer, jsonb, text, uuid, text)', 'EXECUTE')
                      AND NOT has_function_privilege('public', 'intake.lock_document(uuid, text, text)', 'EXECUTE'),
                      'function grants');

-- ---- Upload, job, duplicate -------------------------------------------------------------------
SET ROLE health_web_write;
SELECT document_id AS doc, sha256 AS sha, status AS st, duplicate AS dup
  FROM intake.receive_upload('00000000-0000-4000-8000-000000000001', 'default', 'synthetic-panel.md', 'text/markdown',
                             convert_to('Synthetic marker 4.2 mmol/L', 'UTF8'), 'web', 'google:user@example.com') \gset
SELECT document_id AS doc2 FROM intake.receive_upload('00000000-0000-4000-8000-000000000002', 'default', 'second.md',
       'text/markdown', convert_to('Second synthetic file', 'UTF8'), 'cli', 'local:test') \gset
SELECT document_id AS again, duplicate AS dup_again FROM intake.receive_upload('00000000-0000-4000-8000-000000000003',
       'default', 'renamed.md', 'text/markdown', convert_to('Synthetic marker 4.2 mmol/L', 'UTF8'), 'web', 'local:test') \gset
RESET ROLE;
SELECT pg_temp.assert(:'st' = 'received' AND NOT :'dup'::boolean
                      AND :'sha' = encode(sha256(convert_to('Synthetic marker 4.2 mmol/L', 'UTF8')), 'hex'),
                      'upload received, hash computed by the database');
SELECT pg_temp.assert(:'again' = :'doc' AND :'dup_again'::boolean, 'same bytes return the existing upload');
SELECT pg_temp.assert((SELECT count(*) FROM ops.jobs WHERE kind = 'intake_extract' AND state = 'queued') = 1,
                      'one queued extraction job for two uploads');
SELECT pg_temp.assert((SELECT count(*) FROM intake.events WHERE event = 'uploaded') = 2, 'upload events');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT * FROM intake.receive_upload(gen_random_uuid(), 'default', 'bad.exe', 'application/x-msdownload',
                                          '\x00'::bytea, 'web', 'local:test')$q$, '23514', 'media type allow-list');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT * FROM intake.receive_upload(gen_random_uuid(), 'default', '../x.md', 'text/markdown',
                                          '\x41'::bytea, 'web', 'local:test')$q$, '23514', 'no path in file names');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT * FROM intake.receive_upload(gen_random_uuid(), 'nobody', 'x.md', 'text/markdown',
                                          '\x41'::bytea, 'web', 'local:test')$q$, '22023', 'unknown subject');

-- ---- Extraction (worker) ------------------------------------------------------------------------
SET ROLE health_stats_writer;
SELECT id AS claimed, attempts AS tries FROM intake.claim_extraction('worker:test') \gset
SELECT intake.record_extraction(:'claimed', '["Synthetic marker 4.2 mmol/L\nExamplol 5 mg\nTotal 12.50 EUR\nExamplol 12.50"]',
                                'markdown_text', 'worker:test');
SELECT id AS claimed2 FROM intake.claim_extraction('worker:test') \gset
SELECT intake.fail_extraction(:'claimed2', 'unreadable', 'worker:test');
RESET ROLE;
SELECT pg_temp.assert(:'claimed' = :'doc' AND :'tries' = '1', 'oldest upload claimed first');
SELECT pg_temp.assert((SELECT status = 'extracted' AND original IS NULL FROM intake.uploads WHERE id = :'doc'),
                      'extracted upload keeps no bytes');
SELECT pg_temp.assert((SELECT sha256 = :'sha' AND extraction_method = 'markdown_text' AND jsonb_array_length(pages) = 1
                         FROM intake.documents WHERE id = :'doc'), 'document row with the same id and hash');
SELECT pg_temp.assert((SELECT status = 'failed' AND failure_code = 'unreadable' AND original IS NOT NULL
                         FROM intake.uploads WHERE id = :'doc2'), 'failed upload keeps its bytes for a retry');
SELECT pg_temp.expect_error('health_stats_writer',
    $q$SELECT intake.fail_extraction('00000000-0000-4000-8000-000000000002', 'unreadable', 'worker:test')$q$,
    '22023', 'only an extracting upload can fail');
SET ROLE health_web_write;
SELECT status AS retried FROM intake.retry_extraction(:'doc2', 'default', 'local:test') \gset
RESET ROLE;
SELECT pg_temp.assert(:'retried' = 'received', 'retry queues the upload again');
-- A crashing file: the fourth claim fails it instead of retrying forever.
UPDATE intake.uploads SET status = 'extracting', attempts = 3 WHERE id = :'doc2';
SET ROLE health_stats_writer;
SELECT id IS NULL AS none_left FROM intake.claim_extraction('worker:test') \gset
RESET ROLE;
SELECT pg_temp.assert(:'none_left'::boolean AND (SELECT failure_code = 'extraction_error' FROM intake.uploads
                                                  WHERE id = :'doc2'), 'attempt limit');

-- ---- Draft request lifecycle ----------------------------------------------------------------------
SET ROLE health_web_write;
SELECT status AS rq FROM intake.request_draft('00000000-0000-4000-8000-0000000000a1', :'doc', 'default', :'sha', NULL,
       '  only page 1  ', 'web', 'google:user@example.com') \gset
SELECT note AS rq_note FROM intake.request_draft('00000000-0000-4000-8000-0000000000a1', :'doc', 'default', :'sha', NULL,
       'only page 1', 'web', 'google:user@example.com') \gset
RESET ROLE;
SELECT pg_temp.assert(:'rq' = 'requested' AND :'rq_note' = 'only page 1', 'request stored once (idempotent by id)');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT intake.request_draft(gen_random_uuid(), '00000000-0000-4000-8000-000000000001', 'default',
                                   encode(sha256(convert_to('Synthetic marker 4.2 mmol/L', 'UTF8')), 'hex'), NULL, NULL,
                                   'web', 'local:test')$q$, '23505', 'one open request per upload');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT intake.request_draft(gen_random_uuid(), '00000000-0000-4000-8000-000000000001', 'default',
                                   repeat('0', 64), NULL, NULL, 'web', 'local:test')$q$, '40001', 'stale source hash');
-- The agent (intake login, added later) claims it.
SELECT status AS claim_status, lease_until > now() AS leased FROM intake.claim_draft(NULL, 'agent:hermes') \gset
SELECT pg_temp.assert(:'claim_status' = 'claimed' AND :'leased'::boolean, 'claimed with a lease');
SELECT pg_temp.assert(intake.claim_draft(NULL, 'agent:hermes') IS NULL, 'a leased request is not claimed twice');
SELECT pg_temp.expect_error('health_web_write',
    format($q$SELECT * FROM intake.add_proposal('%s', 'default', '%s', NULL, '{}'::jsonb, '%s',
                                               '00000000-0000-4000-8000-0000000000a1', 'google:user@example.com')$q$,
           :'doc', :'sha', :'hash1'), '22023', 'only the claimant completes a request');
SELECT revision AS rev1, duplicate AS rev1_dup FROM intake.add_proposal(:'doc', 'default', :'sha', NULL, :'payload',
       :'hash1', '00000000-0000-4000-8000-0000000000a1', 'agent:hermes') \gset
SELECT pg_temp.assert(:'rev1' = '1' AND NOT :'rev1_dup'::boolean
                      AND (SELECT status = 'proposed' AND result_revision = 1 FROM intake.draft_requests
                            WHERE id = '00000000-0000-4000-8000-0000000000a1'), 'agent proposal completes the request');
SELECT pg_temp.assert((SELECT detail->>'author' = 'agent' FROM intake.events WHERE event = 'proposed'), 'proposal author');
-- A revision request, then a person's revision supersedes it.
SET ROLE health_web_write;
SELECT status AS rq2 FROM intake.request_draft('00000000-0000-4000-8000-0000000000a2', :'doc', 'default', :'sha', 1,
       'the date is the sale date', 'web', 'google:user@example.com') \gset
RESET ROLE;
SELECT pg_temp.expect_error('health_web_write',
    format($q$SELECT * FROM intake.add_proposal('%s', 'default', '%s', NULL, '{}'::jsonb, '%s', NULL, 'local:test')$q$,
           :'doc', :'sha', :'hash2'), '40001', 'stale expected revision');
SET ROLE health_web_write;
SELECT revision AS rev2 FROM intake.add_proposal(:'doc', 'default', :'sha', 1, :'payload', :'hash2', NULL,
       'google:user@example.com') \gset
SELECT revision AS rev2_again, duplicate AS rev2_dup FROM intake.add_proposal(:'doc', 'default', :'sha', 2, :'payload',
       :'hash2', NULL, 'google:user@example.com') \gset
RESET ROLE;
SELECT pg_temp.assert(:'rev2' = '2' AND :'rev2_again' = '2' AND :'rev2_dup'::boolean, 'form revision; repeat is a no-op');
SELECT pg_temp.assert((SELECT status = 'superseded' FROM intake.draft_requests
                        WHERE id = '00000000-0000-4000-8000-0000000000a2'), 'form revision supersedes the request');
-- Expired claims are open again; the fourth claim fails the request.
INSERT INTO intake.draft_requests (id, document_id, subject_key, requested_by, channel, consent_at, status, claimed_by,
                                   claimed_at, lease_until, attempts)
VALUES ('00000000-0000-4000-8000-0000000000a3', :'doc', 'default', 'local:test', 'web', now(), 'claimed', 'agent:hermes',
        now() - interval '1 hour', now() - interval '1 minute', 3);
SELECT pg_temp.assert(intake.claim_draft(NULL, 'agent:hermes') IS NULL, 'nothing left to claim');
SELECT pg_temp.assert((SELECT failure_code = 'too_many_attempts' FROM intake.draft_requests
                        WHERE id = '00000000-0000-4000-8000-0000000000a3'), 'claim attempt limit');

-- ---- Decisions and filing ---------------------------------------------------------------------------
SELECT pg_temp.expect_error('health_web_write',
    format($q$SELECT intake.decide('%s', 'default', '%s', 1, '%s', 'accept', 'ok', false, 'local:test')$q$,
           :'doc', :'sha', :'hash1'), '40001', 'only the latest revision can be decided');
SELECT pg_temp.expect_error('health_web_write',
    format($q$SELECT intake.decide('%s', 'default', '%s', 2, '%s', 'accept', 'ok', false, 'local:test')$q$,
           :'doc', :'sha', :'hash2'), '22023', 'clarifications must be acknowledged');
SELECT pg_temp.expect_error('health_web_write',
    format($q$SELECT intake.decide('%s', 'default', '%s', 2, '%s', 'defer', 'later', true, 'local:test')$q$,
           :'doc', :'sha', :'hash2'), '22023', 'acknowledging applies only to accept');
SET ROLE health_web_write;
SELECT decision AS deferred FROM intake.decide(:'doc', 'default', :'sha', 2, :'hash2', 'defer', 'check the date', false,
       'google:user@example.com') \gset
SELECT id AS decision_id FROM intake.decide(:'doc', 'default', :'sha', 2, :'hash2', 'accept', 'matches the original',
       true, 'google:user@example.com') \gset
RESET ROLE;
SELECT pg_temp.assert(:'deferred' = 'defer', 'defer recorded');
SELECT pg_temp.assert((SELECT revision = 2 AND proposal_sha256 = :'hash2' AND decision_id = :'decision_id'
                         FROM health.accepted_intakes WHERE document_id = :'doc'), 'accepted snapshot');
SELECT pg_temp.assert((SELECT f.path = 'intake/' || :'sha' || '.md' AND f.kind = 'laboratory'
                              AND f.evidence_domain = 'clinical' AND f.ingest_source = 'reviewed_medical'
                              AND d.kind = 'laboratory' AND d.content LIKE 'Synthetic panel%Human-reviewed%Page 1%'
                              AND d.trust_note LIKE '%explicitly accepted with 1 unresolved clarification%'
                         FROM health.accepted_intakes a JOIN health.source_files f ON f.id = a.source_file_id
                         JOIN health.documents d ON d.source_file_id = f.id WHERE a.document_id = :'doc'),
                      'filed source file and document');
SELECT pg_temp.assert((SELECT count(*) FROM health.medication_orders WHERE document_id = :'doc'
                         AND drug_name = 'Examplol' AND start_date = DATE '2024-03-04'
                         AND indication_source = 'not_documented') = 1, 'medication order');
SELECT pg_temp.assert((SELECT count(*) FROM health.intake_laboratory_results WHERE document_id = :'doc'
                         AND result_text = '<4.2' AND unit = 'mmol/L' AND collection_date = DATE '2024-03-04') = 1,
                      'lab line kept as written');
SELECT pg_temp.assert((SELECT total_price = 12.50 AND currency = 'EUR' FROM health.pharmacy_sales WHERE document_id = :'doc')
                      AND (SELECT count(*) FROM health.pharmacy_items WHERE document_id = :'doc' AND line_total = 12.50) = 1,
                      'pharmacy sale and item');
SELECT pg_temp.assert(NOT EXISTS (SELECT 1 FROM health.observations o JOIN health.observation_sources s
                                    ON s.observation_id = o.id JOIN health.source_records r ON r.id = s.record_id
                                   JOIN health.accepted_intakes a ON a.source_file_id = r.source_file_id),
                      'intake lab results are not observations');
SELECT pg_temp.expect_error('health_web_write',
    format($q$SELECT * FROM intake.add_proposal('%s', 'default', '%s', 2, '{}'::jsonb, '%s', NULL, 'local:test')$q$,
           :'doc', :'sha', :'hash1'), '22023', 'accepted uploads are immutable');
SELECT pg_temp.expect_error('health_web_write',
    format($q$SELECT intake.decide('%s', 'default', '%s', 2, '%s', 'reject', 'no', false, 'local:test')$q$,
           :'doc', :'sha', :'hash2'), '22023', 'no decision after acceptance');
SELECT pg_temp.expect_error('health_web_write',
    format($q$SELECT intake.request_draft(gen_random_uuid(), '%s', 'default', '%s', 2, NULL, 'web', 'local:test')$q$,
           :'doc', :'sha'), '22023', 'no draft request after acceptance');

-- ---- File as unverified ------------------------------------------------------------------------------
UPDATE intake.uploads SET status = 'extracting', failure_code = NULL, finished_at = NULL, attempts = 0 WHERE id = :'doc2';
SET ROLE health_stats_writer;
SELECT intake.record_extraction(:'doc2', '["Second synthetic file"]', 'markdown_text', 'worker:test');
SET ROLE health_web_write;
SELECT filed_document_id AS filed, duplicate AS filed_dup FROM intake.file_unverified(:'doc2', 'default',
       encode(sha256(convert_to('Second synthetic file', 'UTF8')), 'hex'), 'local:test') \gset
SELECT filed_document_id AS filed_again, duplicate AS filed_again_dup FROM intake.file_unverified(:'doc2', 'default',
       encode(sha256(convert_to('Second synthetic file', 'UTF8')), 'hex'), 'local:test') \gset
RESET ROLE;
SELECT pg_temp.assert(NOT :'filed_dup'::boolean AND :'filed_again' = :'filed' AND :'filed_again_dup'::boolean,
                      'filed once');
SELECT pg_temp.assert((SELECT kind = 'unverified_document' AND content LIKE 'UNVERIFIED DOCUMENT TRANSCRIPTION%Section 1%'
                         FROM health.documents WHERE id = :'filed'), 'unverified document text');
-- The existing deletion still applies to an intake filing.
SELECT pg_temp.assert(health.delete_filed_document('default', :'filed',
                          encode(sha256(convert_to('Second synthetic file', 'UTF8')), 'hex'), NULL, NULL, false,
                          'second.md', 'local:test', 'synthetic deletion'), 'filed upload can be deleted');
SELECT pg_temp.expect_error('health_web_write',
    format($q$SELECT * FROM intake.file_unverified('%s', 'default', encode(sha256(convert_to('Second synthetic file', 'UTF8')), 'hex'), 'local:test')$q$,
           :'doc2'), '22023', 'deleted uploads are gone');

-- ---- Job kinds --------------------------------------------------------------------------------------
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT ops.request_job(gen_random_uuid(), 'intake_extract', NULL, '{}', 'local:test', 'by hand')$q$,
    '22023', 'intake_extract is not requestable');

ROLLBACK;

\echo 'ALL 007 CHECKS PASSED'
