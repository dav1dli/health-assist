-- Assertion checks for src/db/schema/003_profile_without_muscle_mass.sql. Run as the
-- bootstrap superuser after roles.sql, 001, 002 and 003. Every check raises on failure
-- (psql ON_ERROR_STOP); all data written here is synthetic and rolled back at the end.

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

-- The table, its function and its lock id are gone.
SELECT pg_temp.assert(to_regclass('profile.muscle_mass_entries') IS NULL, 'muscle mass table dropped');
SELECT pg_temp.assert(NOT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                                   WHERE n.nspname = 'profile' AND p.proname = 'add_muscle_mass'),
                      'add_muscle_mass dropped');
SELECT pg_temp.assert(NOT EXISTS (SELECT 1 FROM ops.lock_ids WHERE name = 'profile_muscle_mass'), 'lock id removed');
SELECT pg_temp.assert(NOT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                                   WHERE n.nspname = 'profile' AND c.relname LIKE 'muscle_mass%'),
                      'no muscle mass indexes left');
SELECT pg_temp.assert(obj_description('profile'::regnamespace, 'pg_namespace') NOT LIKE '%muscle%', 'schema comment');

-- The rest of the profile is untouched: tables, functions and grants.
SELECT pg_temp.assert((SELECT array_agg(c.relname::text ORDER BY c.relname) FROM pg_class c
                         JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'profile' AND c.relkind = 'r') = ARRAY['activity_goal_entries', 'entries'],
                      'remaining profile tables');
SELECT pg_temp.assert(has_function_privilege('health_web_write',
                          'profile.add_entry(text, text, date, numeric, date, bigint, text)', 'EXECUTE')
                      AND has_function_privilege('health_web_write',
                          'profile.add_activity_goals(text, integer, integer, bigint, text)', 'EXECUTE'),
                      'other profile writes still granted');
DO $$
DECLARE v_status TEXT;
BEGIN
    SET LOCAL ROLE health_web_write;
    SELECT status INTO v_status FROM profile.add_activity_goals('default', 300, 9000, 0, 'google:user@example.test');
    RESET ROLE;
    IF v_status IS DISTINCT FROM 'saved' THEN
        RAISE EXCEPTION 'CHECK FAILED [goals still writable]: %', v_status;
    END IF;
END $$;
SELECT pg_temp.assert(has_table_privilege('health_web_read', 'profile.entries', 'SELECT')
                      AND has_table_privilege('health_agent', 'profile.activity_goal_entries', 'SELECT'),
                      'profile reads still granted');

ROLLBACK;

\echo 'ALL 003 CHECKS PASSED'
