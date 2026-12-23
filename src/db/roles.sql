-- Database logins for Health Assist (data-model.md §9.2).
--
-- Run once per database by the bootstrap superuser, connected to the target database.
-- Idempotent: re-running creates missing logins and refreshes passwords and settings.
--
-- Passwords are read from one file per login, mounted into the PostgreSQL container:
--   /run/health-postgres-secrets/postgres_<name>_password
-- where <name> is the login without the "health_" prefix (e.g. postgres_web_read_password).
--
-- | Login               | Purpose                                         | Session settings            |
-- |---------------------|-------------------------------------------------|-----------------------------|
-- | health_migrator     | owns every object; migrations; bundle loading   | 120 s statement timeout     |
-- | health_agent        | medical API / MCP for the agent (read-only)     | read-only, 15 s timeout     |
-- | health_web_read     | web reads and principal lookup (read-only)      | read-only, 15 s timeout     |
-- | health_web_write    | web writes through SECURITY DEFINER functions   | 30 s timeout                |
-- | health_stats_writer | wellbeing stats refresh and the job worker      | 120 s timeout               |
-- | health_intake_agent | intake service for the agent: drafts only       | 30 s timeout                |
-- | health_device_ingest| PulsHealth uploads: authenticate, store batches | 30 s timeout                |
--
-- Object privileges are granted by the schema files (src/db/schema/*.sql), not here.

DO $roles$
DECLARE
    login         TEXT;
    login_name    TEXT;
    secret        TEXT;
    settings      CONSTANT JSONB := jsonb_build_object(
        'migrator',     jsonb_build_object('statement_timeout', '120s'),
        'agent',        jsonb_build_object('statement_timeout', '15s', 'default_transaction_read_only', 'on'),
        'web_read',     jsonb_build_object('statement_timeout', '15s', 'default_transaction_read_only', 'on'),
        'web_write',    jsonb_build_object('statement_timeout', '30s'),
        'stats_writer', jsonb_build_object('statement_timeout', '120s'),
        'intake_agent', jsonb_build_object('statement_timeout', '30s'),
        'device_ingest', jsonb_build_object('statement_timeout', '30s'));
    setting       RECORD;
BEGIN
    FOR login IN SELECT jsonb_object_keys(settings) LOOP
        login_name := 'health_' || login;
        IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = login_name) THEN
            EXECUTE format('CREATE ROLE %I LOGIN', login_name);
        END IF;
        EXECUTE format('ALTER ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT '
                       'NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 20', login_name);

        secret := btrim(pg_read_file('/run/health-postgres-secrets/postgres_' || login || '_password'),
                        E' \t\r\n');
        IF secret IS NULL OR length(secret) < 16 THEN
            RAISE EXCEPTION 'password file for % is missing or shorter than 16 characters', login_name;
        END IF;
        EXECUTE format('ALTER ROLE %I PASSWORD %L', login_name, secret);

        -- Per-login session defaults, scoped to this database only.
        FOR setting IN SELECT key, value FROM jsonb_each_text(settings -> login) LOOP
            EXECUTE format('ALTER ROLE %I IN DATABASE %I SET %I = %L',
                           login_name, current_database(), setting.key, setting.value);
        END LOOP;
    END LOOP;

    -- Nobody but the listed logins may connect; only the migrator may create schemas.
    EXECUTE format('REVOKE ALL ON DATABASE %I FROM PUBLIC', current_database());
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO health_migrator, health_agent, health_web_read, '
                   'health_web_write, health_stats_writer, health_intake_agent, health_device_ingest', current_database());
    EXECUTE format('GRANT CREATE ON DATABASE %I TO health_migrator', current_database());
END
$roles$;

-- The public schema is unused.
REVOKE ALL ON SCHEMA public FROM PUBLIC;
