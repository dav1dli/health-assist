-- =====================================================================================
-- 014_device_sync.sql — Apple Health sync through the PulsHealth app: connections and batches
-- =====================================================================================
-- Runs as health_migrator inside one transaction started by the migration runner.
-- Design: docs/spec/apple-health-sync.md; component docs/components/device-ingest.md.
-- Needs the login health_device_ingest (src/db/roles.sql, applied by the bootstrap).
--
-- 1. device_sync.settings: one row, the public base URL the phones use and the tier
--    (free: five types, full: every used type). No row until an admin saves it.
-- 2. device_sync.connections: one phone (PulsHealth install) per row, bound to a subject, with
--    its X-User-ID and the SHA-256 of its bearer token (the token itself is never stored).
--    Revoked connections are kept. device_sync.connection_events is their audit.
-- 3. device_sync.batches: every accepted upload verbatim (gzipped NDJSON) with its header facts;
--    the importer into observations reads these later. A batch ID is stored once per connection.
-- 4. Functions: admin changes for health_web_write; authenticate and store_batch for
--    health_device_ingest, which has no table privileges at all.
--
-- Bundles: the four tables are new carried tables (TABLE_ADDING_MIGRATIONS); no column of an
-- existing carried table changes.

CREATE SCHEMA device_sync;
COMMENT ON SCHEMA device_sync IS 'Apple Health sync (PulsHealth): connections, received batches';

-- ---- 1. Settings ---------------------------------------------------------------------------------
CREATE TABLE device_sync.settings (
    id         SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    public_url TEXT NOT NULL CHECK (length(public_url) BETWEEN 8 AND 300
                                    AND public_url ~ '^https?://[^[:space:]/?#]+(/[^[:space:]?#]*)?$'
                                    AND public_url !~ '/$'),
    tier       TEXT NOT NULL CHECK (tier IN ('free', 'full')),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by TEXT NOT NULL CHECK (length(updated_by) BETWEEN 1 AND 320)
);
COMMENT ON TABLE device_sync.settings IS 'Base URL the phones upload to and the sync tier (one row)';

-- ---- 2. Connections --------------------------------------------------------------------------------
CREATE TABLE device_sync.connections (
    id               BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    subject_key      TEXT NOT NULL REFERENCES health.subjects,
    label            TEXT NOT NULL CHECK (length(btrim(label)) BETWEEN 1 AND 100),
    app              TEXT NOT NULL DEFAULT 'pulshealth' CHECK (app IN ('pulshealth')),
    user_id          UUID NOT NULL UNIQUE,
    token_sha256     TEXT NOT NULL UNIQUE CHECK (token_sha256 ~ '^[0-9a-f]{64}$'),
    token_hint       TEXT NOT NULL CHECK (token_hint ~ '^[A-Za-z0-9_-]{4}$'),
    token_created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_by       TEXT NOT NULL CHECK (length(created_by) BETWEEN 1 AND 320),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_by       TEXT CHECK (length(revoked_by) BETWEEN 1 AND 320),
    revoked_at       TIMESTAMPTZ,
    last_seen_at     TIMESTAMPTZ,
    CHECK ((revoked_at IS NULL) = (revoked_by IS NULL)),
    UNIQUE (id, subject_key)
);
COMMENT ON TABLE device_sync.connections IS 'One phone uploading through PulsHealth: subject, X-User-ID, token hash (revoked kept)';
COMMENT ON COLUMN device_sync.connections.token_hint IS 'Last four characters of the token, to tell tokens apart';

CREATE TABLE device_sync.connection_events (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    connection_id BIGINT NOT NULL REFERENCES device_sync.connections,
    event         TEXT NOT NULL CHECK (event IN ('created', 'token_regenerated', 'revoked')),
    actor         TEXT NOT NULL CHECK (length(actor) BETWEEN 1 AND 320),
    at            TIMESTAMPTZ NOT NULL DEFAULT now()
);
COMMENT ON TABLE device_sync.connection_events IS 'Audit of connection changes';
CREATE INDEX connection_events_connection ON device_sync.connection_events (connection_id, id);

-- ---- 3. Batches ------------------------------------------------------------------------------------
CREATE TABLE device_sync.batches (
    id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    connection_id  BIGINT NOT NULL,
    subject_key    TEXT NOT NULL,
    batch_id       UUID NOT NULL,
    received_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    reason         TEXT NOT NULL CHECK (reason IN ('backfill', 'incremental', 'manual', 'reconciliation')),
    wake_trigger   TEXT CHECK (length(wake_trigger) BETWEEN 1 AND 40),
    client_version TEXT CHECK (length(client_version) BETWEEN 1 AND 100),
    line_counts    JSONB NOT NULL CHECK (jsonb_typeof(line_counts) = 'object'),
    type_counts    JSONB NOT NULL CHECK (jsonb_typeof(type_counts) = 'object'),
    body_gzip      BYTEA NOT NULL CHECK (octet_length(body_gzip) BETWEEN 1 AND 268435456),
    body_sha256    TEXT NOT NULL CHECK (body_sha256 ~ '^[0-9a-f]{64}$'),
    body_bytes     BIGINT NOT NULL CHECK (body_bytes BETWEEN 1 AND 134217728),
    UNIQUE (connection_id, batch_id),
    FOREIGN KEY (connection_id, subject_key) REFERENCES device_sync.connections (id, subject_key)
);
COMMENT ON TABLE device_sync.batches IS 'Accepted PulsHealth upload, verbatim (gzipped NDJSON); not yet imported';
COMMENT ON COLUMN device_sync.batches.body_sha256 IS 'SHA-256 of the decompressed NDJSON';
COMMENT ON COLUMN device_sync.batches.body_bytes IS 'Size of the decompressed NDJSON';
CREATE INDEX batches_connection_received ON device_sync.batches (connection_id, received_at DESC);

-- ---- 4. Functions ----------------------------------------------------------------------------------
CREATE FUNCTION device_sync.check_actor(p_actor TEXT) RETURNS VOID
    LANGUAGE plpgsql IMMUTABLE
    SET search_path = pg_catalog
AS $$
BEGIN
    IF p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320 THEN
        RAISE EXCEPTION 'invalid actor' USING ERRCODE = '22023';
    END IF;
END
$$;

CREATE FUNCTION device_sync.set_settings(p_public_url TEXT, p_tier TEXT, p_actor TEXT) RETURNS device_sync.settings
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, device_sync
AS $$
DECLARE v_row device_sync.settings;
BEGIN
    PERFORM device_sync.check_actor(p_actor);
    INSERT INTO device_sync.settings (id, public_url, tier, updated_by) VALUES (1, p_public_url, p_tier, p_actor)
    ON CONFLICT (id) DO UPDATE SET public_url = EXCLUDED.public_url, tier = EXCLUDED.tier,
                                   updated_at = now(), updated_by = EXCLUDED.updated_by
    RETURNING * INTO v_row;
    RETURN v_row;
END
$$;

CREATE FUNCTION device_sync.create_connection(p_subject_key TEXT, p_label TEXT, p_user_id UUID, p_token_sha256 TEXT,
                                              p_token_hint TEXT, p_actor TEXT) RETURNS device_sync.connections
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, device_sync
AS $$
DECLARE v_row device_sync.connections;
BEGIN
    PERFORM device_sync.check_actor(p_actor);
    INSERT INTO device_sync.connections (subject_key, label, user_id, token_sha256, token_hint, created_by)
    VALUES (p_subject_key, btrim(p_label), p_user_id, p_token_sha256, p_token_hint, p_actor)
    RETURNING * INTO v_row;
    INSERT INTO device_sync.connection_events (connection_id, event, actor) VALUES (v_row.id, 'created', p_actor);
    RETURN v_row;
END
$$;

-- A new token for an active connection (the old one stops working at once); 22023 when the
-- connection is unknown or revoked.
CREATE FUNCTION device_sync.regenerate_token(p_id BIGINT, p_token_sha256 TEXT, p_token_hint TEXT, p_actor TEXT)
    RETURNS device_sync.connections
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, device_sync
AS $$
DECLARE v_row device_sync.connections;
BEGIN
    PERFORM device_sync.check_actor(p_actor);
    UPDATE device_sync.connections SET token_sha256 = p_token_sha256, token_hint = p_token_hint, token_created_at = now()
     WHERE id = p_id AND revoked_at IS NULL
    RETURNING * INTO v_row;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no active connection %', p_id USING ERRCODE = '22023';
    END IF;
    INSERT INTO device_sync.connection_events (connection_id, event, actor) VALUES (p_id, 'token_regenerated', p_actor);
    RETURN v_row;
END
$$;

CREATE FUNCTION device_sync.revoke_connection(p_id BIGINT, p_actor TEXT) RETURNS device_sync.connections
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, device_sync
AS $$
DECLARE v_row device_sync.connections;
BEGIN
    PERFORM device_sync.check_actor(p_actor);
    UPDATE device_sync.connections SET revoked_at = now(), revoked_by = p_actor
     WHERE id = p_id AND revoked_at IS NULL
    RETURNING * INTO v_row;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no active connection %', p_id USING ERRCODE = '22023';
    END IF;
    INSERT INTO device_sync.connection_events (connection_id, event, actor) VALUES (p_id, 'revoked', p_actor);
    RETURN v_row;
END
$$;

-- The connection a token and X-User-ID belong to. status: 'ok', 'unauthorized' (unknown or
-- revoked token) or 'wrong_user' (the token's connection has another user id). Records
-- last_seen_at on 'ok'.
CREATE FUNCTION device_sync.authenticate(p_token_sha256 TEXT, p_user_id UUID,
                                         OUT status TEXT, OUT connection_id BIGINT, OUT subject_key TEXT)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, device_sync
AS $$
DECLARE v_row device_sync.connections;
BEGIN
    SELECT * INTO v_row FROM device_sync.connections c
     WHERE c.token_sha256 = p_token_sha256 AND c.revoked_at IS NULL;
    IF NOT FOUND THEN
        status := 'unauthorized';
        RETURN;
    END IF;
    IF v_row.user_id IS DISTINCT FROM p_user_id THEN
        status := 'wrong_user';
        RETURN;
    END IF;
    UPDATE device_sync.connections c SET last_seen_at = now() WHERE c.id = v_row.id;
    status := 'ok';
    connection_id := v_row.id;
    subject_key := v_row.subject_key;
END
$$;

-- Authenticate and store one batch in one transaction. Returns 'stored', 'replay' (this batch
-- ID is already stored for the connection), 'unauthorized' or 'wrong_user'.
CREATE FUNCTION device_sync.store_batch(p_token_sha256 TEXT, p_user_id UUID, p_batch_id UUID, p_reason TEXT,
                                        p_wake_trigger TEXT, p_client_version TEXT, p_line_counts JSONB,
                                        p_type_counts JSONB, p_body_gzip BYTEA, p_body_sha256 TEXT,
                                        p_body_bytes BIGINT) RETURNS TEXT
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, device_sync
AS $$
DECLARE
    v_auth RECORD;
BEGIN
    SELECT * INTO v_auth FROM device_sync.authenticate(p_token_sha256, p_user_id);
    IF v_auth.status <> 'ok' THEN
        RETURN v_auth.status;
    END IF;
    INSERT INTO device_sync.batches (connection_id, subject_key, batch_id, reason, wake_trigger, client_version,
                                     line_counts, type_counts, body_gzip, body_sha256, body_bytes)
    VALUES (v_auth.connection_id, v_auth.subject_key, p_batch_id, p_reason, NULLIF(p_wake_trigger, ''),
            NULLIF(p_client_version, ''), p_line_counts, p_type_counts, p_body_gzip, p_body_sha256, p_body_bytes)
    ON CONFLICT (connection_id, batch_id) DO NOTHING;
    RETURN CASE WHEN FOUND THEN 'stored' ELSE 'replay' END;
END
$$;

-- ---- 5. Privileges ---------------------------------------------------------------------------------
REVOKE ALL ON SCHEMA device_sync FROM PUBLIC;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA device_sync FROM PUBLIC;
GRANT USAGE ON SCHEMA device_sync TO health_web_read, health_web_write, health_device_ingest;

GRANT SELECT ON device_sync.settings, device_sync.connection_events TO health_web_read, health_web_write;
GRANT SELECT (id, subject_key, label, app, user_id, token_hint, token_created_at, created_by, created_at,
              revoked_by, revoked_at, last_seen_at) ON device_sync.connections TO health_web_read, health_web_write;
GRANT SELECT (id, connection_id, subject_key, batch_id, received_at, reason, wake_trigger, client_version,
              line_counts, type_counts, body_sha256, body_bytes) ON device_sync.batches TO health_web_read, health_web_write;

GRANT EXECUTE ON FUNCTION
    device_sync.set_settings(TEXT, TEXT, TEXT),
    device_sync.create_connection(TEXT, TEXT, UUID, TEXT, TEXT, TEXT),
    device_sync.regenerate_token(BIGINT, TEXT, TEXT, TEXT),
    device_sync.revoke_connection(BIGINT, TEXT)
    TO health_web_write;
GRANT EXECUTE ON FUNCTION
    device_sync.authenticate(TEXT, UUID),
    device_sync.store_batch(TEXT, UUID, UUID, TEXT, TEXT, TEXT, JSONB, JSONB, BYTEA, TEXT, BIGINT)
    TO health_device_ingest;
