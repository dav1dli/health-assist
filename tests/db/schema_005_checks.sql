-- Assertion checks for src/db/schema/005_backups.sql. Run as the bootstrap superuser
-- after roles.sql and 001-005. Every check raises on failure (psql ON_ERROR_STOP); all
-- data written here is synthetic and rolled back at the end.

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

-- Lock registry and ownership.
SELECT pg_temp.assert(ops.lock_id('backup') = 72419342, 'backup lock registered');
SELECT pg_temp.assert((SELECT tableowner FROM pg_tables WHERE schemaname = 'ops' AND tablename = 'backups')
                      = 'health_migrator', 'owned by the migrator');

-- Grants: the web reads, nobody else but the owner writes.
SELECT pg_temp.assert(has_table_privilege('health_web_read', 'ops.backups', 'SELECT'), 'web reads backups');
SELECT pg_temp.assert(NOT has_table_privilege(r, 'ops.backups', p), 'no ' || p || ' for ' || r)
  FROM unnest(ARRAY['health_web_read', 'health_web_write', 'health_stats_writer', 'health_agent']) r,
       unnest(ARRAY['INSERT', 'UPDATE', 'DELETE']) p;
SELECT pg_temp.assert(NOT has_table_privilege(r, 'ops.backups', 'SELECT'), 'no SELECT for ' || r)
  FROM unnest(ARRAY['health_web_write', 'health_stats_writer', 'health_agent']) r;

-- Valid rows (as the owner, like `backup create`).
SET ROLE health_migrator;
INSERT INTO ops.backups (started_at, result, file_name, size_bytes, sha256, kept, deleted, recorded_by)
VALUES (now() - interval '1 minute', 'succeeded', 'health-assist-backup-20240101T000000Z.bundle', 1234,
        repeat('a', 64), 3, 1, 'local:test');
INSERT INTO ops.backups (started_at, result, error_code, recorded_by)
VALUES (now(), 'failed', 'insufficient_space', 'local:test');
RESET ROLE;
SET ROLE health_web_read;
SELECT pg_temp.assert((SELECT count(*) FROM ops.backups) = 2, 'web_read sees the rows');
RESET ROLE;

-- Constraints.
SELECT pg_temp.expect_error('health_migrator',
    $q$INSERT INTO ops.backups (started_at, result, recorded_by) VALUES (now(), 'succeeded', 'local:test')$q$,
    '23514', 'success needs file, size and hash');
SELECT pg_temp.expect_error('health_migrator',
    $q$INSERT INTO ops.backups (started_at, result, recorded_by) VALUES (now(), 'failed', 'local:test')$q$,
    '23514', 'failure needs an error code');
SELECT pg_temp.expect_error('health_migrator',
    $q$INSERT INTO ops.backups (started_at, result, error_code, sha256, recorded_by)
       VALUES (now(), 'failed', 'export_failed', repeat('b', 64), 'local:test')$q$,
    '23514', 'failure has no hash');
SELECT pg_temp.expect_error('health_migrator',
    $q$INSERT INTO ops.backups (started_at, result, file_name, size_bytes, sha256, recorded_by)
       VALUES (now(), 'succeeded', '../etc/passwd', 1, repeat('c', 64), 'local:test')$q$,
    '23514', 'file name without path');
SELECT pg_temp.expect_error('health_migrator',
    $q$INSERT INTO ops.backups (started_at, result, file_name, size_bytes, sha256, recorded_by)
       VALUES (now(), 'succeeded', 'x.bundle', 1, 'ABC', 'local:test')$q$,
    '23514', 'hash is 64 lower-case hex');
SELECT pg_temp.expect_error('health_migrator',
    $q$INSERT INTO ops.backups (started_at, result, error_code, recorded_by)
       VALUES (now(), 'failed', 'made_up', 'local:test')$q$,
    '23514', 'unknown error code');
SELECT pg_temp.expect_error('health_migrator',
    $q$INSERT INTO ops.backups (started_at, finished_at, result, error_code, recorded_by)
       VALUES (now(), now() - interval '1 hour', 'failed', 'interrupted', 'local:test')$q$,
    '23514', 'finished after started');
SELECT pg_temp.expect_error('health_web_read',
    $q$INSERT INTO ops.backups (started_at, result, error_code, recorded_by)
       VALUES (now(), 'failed', 'interrupted', 'local:test')$q$,
    '42501', 'web_read cannot insert');

ROLLBACK;

\echo 'ALL 005 CHECKS PASSED'
