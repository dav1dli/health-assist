-- Assertion checks for src/db/schema/014_device_sync.sql. Run as the bootstrap superuser after
-- roles.sql and 001-014. Every check raises on failure (psql ON_ERROR_STOP); all data written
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

-- ---- Login and grants ---------------------------------------------------------------------------
SELECT pg_temp.assert((SELECT rolcanlogin AND NOT rolsuper AND NOT rolcreaterole FROM pg_roles
                        WHERE rolname = 'health_device_ingest'), 'device_ingest is a plain login');
SELECT pg_temp.assert(has_database_privilege('health_device_ingest', current_database(), 'CONNECT'), 'device_ingest connects');
SELECT pg_temp.assert(
    has_function_privilege('health_device_ingest', 'device_sync.store_batch(text, uuid, uuid, text, text, text, jsonb, jsonb, bytea, text, bigint)', 'EXECUTE')
    AND has_function_privilege('health_device_ingest', 'device_sync.authenticate(text, uuid)', 'EXECUTE')
    AND NOT has_function_privilege('health_device_ingest', 'device_sync.create_connection(text, text, uuid, text, text, text)', 'EXECUTE')
    AND NOT has_function_privilege('health_web_write', 'device_sync.store_batch(text, uuid, uuid, text, text, text, jsonb, jsonb, bytea, text, bigint)', 'EXECUTE')
    AND has_function_privilege('health_web_write', 'device_sync.create_connection(text, text, uuid, text, text, text)', 'EXECUTE')
    AND has_function_privilege('health_web_write', 'device_sync.regenerate_token(bigint, text, text, text)', 'EXECUTE')
    AND has_function_privilege('health_web_write', 'device_sync.revoke_connection(bigint, text)', 'EXECUTE')
    AND has_function_privilege('health_web_write', 'device_sync.set_settings(text, text, text)', 'EXECUTE')
    AND NOT has_function_privilege('health_web_read', 'device_sync.set_settings(text, text, text)', 'EXECUTE')
    AND NOT has_function_privilege('health_agent', 'device_sync.authenticate(text, uuid)', 'EXECUTE'),
    'function grants');
SELECT pg_temp.assert(
    NOT has_table_privilege('health_device_ingest', 'device_sync.connections', 'SELECT')
    AND NOT has_table_privilege('health_device_ingest', 'device_sync.batches', 'INSERT')
    AND NOT has_column_privilege('health_web_read', 'device_sync.connections', 'token_sha256', 'SELECT')
    AND NOT has_column_privilege('health_web_write', 'device_sync.connections', 'token_sha256', 'SELECT')
    AND has_column_privilege('health_web_read', 'device_sync.connections', 'token_hint', 'SELECT')
    AND NOT has_column_privilege('health_web_read', 'device_sync.batches', 'body_gzip', 'SELECT')
    AND has_column_privilege('health_web_read', 'device_sync.batches', 'type_counts', 'SELECT')
    AND has_table_privilege('health_web_read', 'device_sync.settings', 'SELECT')
    AND NOT has_table_privilege('health_web_write', 'device_sync.connections', 'INSERT')
    AND NOT has_schema_privilege('health_agent', 'device_sync', 'USAGE')
    AND NOT has_schema_privilege('health_intake_agent', 'device_sync', 'USAGE'),
    'table grants: no token hashes or bodies for the web, nothing direct for ingest');

-- ---- Settings ---------------------------------------------------------------------------------------
SET ROLE health_web_write;
SELECT public_url AS url FROM device_sync.set_settings('https://host.example.ts.net:8445', 'free', 'local:admin') \gset
SELECT tier AS tier FROM device_sync.set_settings('https://host.example.ts.net:8445', 'full', 'local:admin') \gset
RESET ROLE;
SELECT pg_temp.assert((SELECT count(*) FROM device_sync.settings) = 1 AND :'tier' = 'full', 'settings are one row, updated');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT device_sync.set_settings('https://host.example.ts.net/', 'free', 'local:admin')$q$, '23514', 'trailing slash refused');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT device_sync.set_settings('ftp://host.example', 'free', 'local:admin')$q$, '23514', 'scheme refused');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT device_sync.set_settings('https://host.example', 'gold', 'local:admin')$q$, '23514', 'tier refused');

-- ---- Connections --------------------------------------------------------------------------------------
SET ROLE health_web_write;
SELECT id AS conn FROM device_sync.create_connection('default', ' iPhone ', '0b0e0a0d-0000-4000-8000-00000000c0de',
    repeat('a', 64), 'abcd', 'local:admin') \gset
RESET ROLE;
SELECT pg_temp.assert((SELECT label FROM device_sync.connections WHERE id = :conn) = 'iPhone', 'label trimmed');
SELECT pg_temp.assert((SELECT event FROM device_sync.connection_events WHERE connection_id = :conn) = 'created', 'created event');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT device_sync.create_connection('default', 'x', '0b0e0a0d-0000-4000-8000-00000000c0de', repeat('b', 64), 'abcd', 'local:admin')$q$,
    '23505', 'user id unique');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT device_sync.create_connection('default', 'x', gen_random_uuid(), 'not-a-hash', 'abcd', 'local:admin')$q$,
    '23514', 'hash format');
SELECT pg_temp.expect_error('health_web_write',
    $q$SELECT device_sync.create_connection('nobody', 'x', gen_random_uuid(), repeat('c', 64), 'abcd', 'local:admin')$q$,
    '23503', 'subject must exist');

-- ---- Ingest: authenticate and store -------------------------------------------------------------------------
SET ROLE health_device_ingest;
SELECT status AS s_ok FROM device_sync.authenticate(repeat('a', 64), '0b0e0a0d-0000-4000-8000-00000000c0de') \gset
SELECT status AS s_bad FROM device_sync.authenticate(repeat('f', 64), '0b0e0a0d-0000-4000-8000-00000000c0de') \gset
SELECT status AS s_user FROM device_sync.authenticate(repeat('a', 64), '5ea4d000-0000-4000-8000-000000000001') \gset
SELECT device_sync.store_batch(repeat('a', 64), '0b0e0a0d-0000-4000-8000-00000000c0de', '11111111-0000-4000-8000-000000000001',
    'backfill', 'observer', '1.0 (1)', '{"sampleCount": 2}', '{"HKQuantityTypeIdentifierHeartRate": 2}', '\x1f8b00'::bytea,
    repeat('d', 64), 100) AS first \gset
SELECT device_sync.store_batch(repeat('a', 64), '0b0e0a0d-0000-4000-8000-00000000c0de', '11111111-0000-4000-8000-000000000001',
    'backfill', 'observer', '1.0 (1)', '{"sampleCount": 2}', '{"HKQuantityTypeIdentifierHeartRate": 2}', '\x1f8b00'::bytea,
    repeat('d', 64), 100) AS second \gset
SELECT device_sync.store_batch(repeat('f', 64), '0b0e0a0d-0000-4000-8000-00000000c0de', '11111111-0000-4000-8000-000000000002',
    'backfill', NULL, NULL, '{}', '{}', '\x1f8b00'::bytea, repeat('d', 64), 100) AS unknown \gset
RESET ROLE;
SELECT pg_temp.assert(:'s_ok' = 'ok' AND :'s_bad' = 'unauthorized' AND :'s_user' = 'wrong_user', 'authenticate statuses');
SELECT pg_temp.assert(:'first' = 'stored' AND :'second' = 'replay' AND :'unknown' = 'unauthorized', 'store statuses');
SELECT pg_temp.assert((SELECT count(*) FROM device_sync.batches) = 1
                      AND (SELECT subject_key FROM device_sync.batches) = 'default'
                      AND (SELECT last_seen_at IS NOT NULL FROM device_sync.connections WHERE id = :conn), 'one batch, seen');
SELECT pg_temp.expect_error('health_device_ingest',
    $q$SELECT device_sync.store_batch(repeat('a', 64), '0b0e0a0d-0000-4000-8000-00000000c0de', gen_random_uuid(), 'sometimes', NULL, NULL, '{}', '{}', '\x1f'::bytea, repeat('d', 64), 1)$q$,
    '23514', 'reason checked');

-- ---- Regenerate and revoke --------------------------------------------------------------------------------
SET ROLE health_web_write;
SELECT token_hint AS hint FROM device_sync.regenerate_token(:conn, repeat('e', 64), 'efgh', 'local:admin') \gset
RESET ROLE;
SET ROLE health_device_ingest;
SELECT status AS old_token FROM device_sync.authenticate(repeat('a', 64), '0b0e0a0d-0000-4000-8000-00000000c0de') \gset
SELECT status AS new_token FROM device_sync.authenticate(repeat('e', 64), '0b0e0a0d-0000-4000-8000-00000000c0de') \gset
RESET ROLE;
SELECT pg_temp.assert(:'hint' = 'efgh' AND :'old_token' = 'unauthorized' AND :'new_token' = 'ok', 'regenerated token replaces the old one');
SET ROLE health_web_write;
SELECT revoked_by AS revoker FROM device_sync.revoke_connection(:conn, 'local:admin') \gset
RESET ROLE;
SET ROLE health_device_ingest;
SELECT status AS revoked FROM device_sync.authenticate(repeat('e', 64), '0b0e0a0d-0000-4000-8000-00000000c0de') \gset
RESET ROLE;
SELECT pg_temp.assert(:'revoker' = 'local:admin' AND :'revoked' = 'unauthorized', 'revoked connection refused');
SELECT pg_temp.expect_error('health_web_write', format('SELECT device_sync.revoke_connection(%s, %L)', :conn, 'local:admin'),
    '22023', 'revoke twice refused');
SELECT pg_temp.expect_error('health_web_write', format('SELECT device_sync.regenerate_token(%s, %L, %L, %L)', :conn, repeat('9', 64), 'wxyz', 'local:admin'),
    '22023', 'no new token for a revoked connection');
SELECT pg_temp.assert((SELECT array_agg(event ORDER BY id) FROM device_sync.connection_events WHERE connection_id = :conn)
                      = ARRAY['created', 'token_regenerated', 'revoked'], 'audit trail');
SELECT pg_temp.assert((SELECT count(*) FROM device_sync.batches) = 1, 'batches stay after revoke');

ROLLBACK;

\echo 'ALL 014 CHECKS PASSED'
