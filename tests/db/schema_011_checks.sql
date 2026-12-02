-- Assertion checks for src/db/schema/011_assay_write.sql. Run as the bootstrap superuser after
-- roles.sql and 001-011. Every check raises on failure (psql ON_ERROR_STOP); all data written
-- here is synthetic and rolled back at the end. The full mapping path (fingerprints computed by
-- the application) is covered by tests/backend/test_clinical_stats.py.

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

SELECT pg_temp.assert(has_function_privilege('health_web_write', 'assay.create_mapping(uuid, text, jsonb, text, bigint, text, text)', 'EXECUTE')
                      AND has_function_privilege('health_web_write', 'assay.apply_mapping(uuid, text, bigint, uuid, integer, text, text, text)', 'EXECUTE')
                      AND has_function_privilege('health_web_write', 'assay.link_metric(text, text, text, text)', 'EXECUTE')
                      AND NOT has_function_privilege('health_intake_agent', 'assay.create_mapping(uuid, text, jsonb, text, bigint, text, text)', 'EXECUTE')
                      AND NOT has_function_privilege('health_agent', 'assay.link_metric(text, text, text, text)', 'EXECUTE')
                      AND NOT has_table_privilege('health_web_write', 'assay.mapping_versions', 'INSERT')
                      AND has_table_privilege('health_web_read', 'assay.metric_links', 'SELECT')
                      AND has_table_privilege('health_agent', 'assay.metric_links', 'SELECT'),
                      'grants');

-- ---- Metric links ------------------------------------------------------------------------------------
SET ROLE health_web_write;
SELECT id AS l1 FROM assay.link_metric('lab.legacy_hba1c', 'lab.hba1c', 'synthetic link reason', 'local:test') \gset
SELECT id AS l2 FROM assay.link_metric('lab.legacy_hba1c', 'lab.hba1c', 'synthetic link again', 'local:test') \gset
RESET ROLE;
SELECT pg_temp.assert((SELECT count(*) FROM assay.metric_links WHERE observation_metric = 'lab.legacy_hba1c' AND revoked_at IS NULL) = 1
                      AND (SELECT revoke_reason = 'replaced by a new link' FROM assay.metric_links WHERE id = :l1),
                      'relinking replaces the active link');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT assay.link_metric('lab.x', 'lab.x', 'synthetic same key', 'local:test')$q$, '23514', 'no self link');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT assay.link_metric('lab.y', 'lab.hba1c', 'no', 'local:test')$q$, '22023', 'reason required');
SET ROLE health_web_write;
SELECT assay.unlink_metric(:l2, 'synthetic unlink reason', 'local:test') AS unlinked \gset
RESET ROLE;
SELECT pg_temp.assert(:'unlinked'::boolean AND NOT EXISTS (SELECT 1 FROM assay.metric_links WHERE revoked_at IS NULL),
                      'unlinked');

-- ---- Mapping refusals ------------------------------------------------------------------------------
SELECT pg_temp.expect_error('health_web_write',
    format($q$SELECT assay.create_mapping(gen_random_uuid(), 'default', '{"canonical_metric": "lab.hba1c", "context": {"alias": "x"}, "evidence_result_sha256": "%s"}', '%s', 999999, 'synthetic reason', 'local:test')$q$,
           repeat('a', 64), repeat('b', 64)), '22023', 'evidence must be an accepted line');
SELECT pg_temp.expect_error('health_web_write',
    format($q$SELECT assay.create_mapping(gen_random_uuid(), 'default', '{"canonical_metric": "Lab HbA1c"}', '%s', 1, 'synthetic reason', 'local:test')$q$,
           repeat('b', 64)), '22023', 'metric key format');
SELECT pg_temp.expect_error('health_web_write',
    format($q$SELECT assay.apply_mapping(gen_random_uuid(), 'default', 1, gen_random_uuid(), 1, '%s', 'synthetic reason', 'local:test')$q$,
           repeat('c', 64)), '22023', 'only an approved mapping applies');

ROLLBACK;

\echo 'ALL 011 CHECKS PASSED'
