-- Assertion checks for src/db/schema/012_profile_sex_waist.sql. Run as the bootstrap superuser
-- after roles.sql and 001-012. Synthetic data only, rolled back at the end.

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

SELECT pg_temp.assert(has_function_privilege('health_web_write', 'profile.set_attribute(text, text, text, text)', 'EXECUTE')
                      AND NOT has_table_privilege('health_web_write', 'profile.attributes', 'INSERT')
                      AND has_table_privilege('health_web_read', 'profile.attributes', 'SELECT'), 'grants');

SET ROLE health_web_write;
SELECT value AS v1 FROM profile.set_attribute('default', 'sex', 'female', 'local:test') \gset
SELECT revision AS r2 FROM profile.set_attribute('default', 'sex', NULL, 'local:test') \gset
SELECT status AS waist FROM wellbeing.add_body_measurement('default', 'body_composition.waist_circumference', DATE '2024-01-02', 88.5, 'local:test') \gset
SELECT status AS too_big FROM wellbeing.add_body_measurement('default', 'body_composition.waist_circumference', DATE '2024-01-02', 301, 'local:test') \gset
SELECT status AS weight FROM wellbeing.add_body_measurement('default', 'body_weight', DATE '2024-01-02', 80, 'local:test') \gset
RESET ROLE;
SELECT pg_temp.assert(:'v1' = 'female' AND (SELECT value IS NULL FROM profile.attributes WHERE revision = :r2), 'set and clear');
SELECT pg_temp.expect_error('health_web_write', $q$SELECT profile.set_attribute('default', 'sex', 'other', 'local:test')$q$,
    '22023', 'values');
SELECT pg_temp.assert(:'waist' = 'saved' AND :'too_big' = 'invalid' AND :'weight' = 'saved', 'waist measurement');
SELECT pg_temp.assert((SELECT unit = 'cm' AND origin = 'manual' AND evidence_domain = 'wellbeing' FROM health.observations
                        WHERE metric = 'body_composition.waist_circumference'), 'waist stored as a manual wellbeing value');

ROLLBACK;

\echo 'ALL 012 CHECKS PASSED'
