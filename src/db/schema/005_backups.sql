-- =====================================================================================
-- 005_backups.sql — record of encrypted backups (health-assist backup create)
-- =====================================================================================
-- Runs as health_migrator inside one transaction started by the migration runner.
--
-- 1. Lock registry: 'backup' (one backup at a time, so retention never races).
-- 2. ops.backups: one row per backup attempt (time, result, file name, size and SHA-256
--    of the encrypted bundle, or an error code). Metadata only: never contents, paths
--    outside the backup directory or passwords. Written by `backup create`, which runs
--    as health_migrator (the owner), like `bundle export`.
-- 3. Grants: the web app reads the table for Admin › Operations (system status).
--
-- Bundles: ops.backups is not carried (a restored host starts its own backup history),
-- and no column of a carried table changes, so bundles keep the 001_baseline layout
-- (bundle/archive.py LAYOUT_COMPATIBLE_MIGRATIONS).

-- ---- 1. Lock registry ---------------------------------------------------------------
INSERT INTO ops.lock_ids (name, lock_id, purpose) VALUES
    ('backup', 72419342, 'encrypted backup and its retention');

-- ---- 2. Backup history ----------------------------------------------------------------
CREATE TABLE ops.backups (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    started_at  TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    result      TEXT NOT NULL CHECK (result IN ('succeeded', 'failed')),
    file_name   TEXT CHECK (file_name ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$'),
    size_bytes  BIGINT CHECK (size_bytes >= 0),
    sha256      TEXT CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    error_code  TEXT CHECK (error_code IN ('insufficient_space', 'export_failed', 'interrupted')),
    kept        INTEGER CHECK (kept >= 0),
    deleted     INTEGER CHECK (deleted >= 0),
    recorded_by TEXT NOT NULL CHECK (length(recorded_by) BETWEEN 1 AND 320),
    CHECK (finished_at >= started_at),
    CHECK ((result = 'succeeded' AND file_name IS NOT NULL AND size_bytes IS NOT NULL AND sha256 IS NOT NULL
            AND error_code IS NULL)
        OR (result = 'failed' AND error_code IS NOT NULL AND sha256 IS NULL AND kept IS NULL AND deleted IS NULL))
);
CREATE INDEX backups_finished_idx ON ops.backups (finished_at DESC, id DESC);
COMMENT ON TABLE ops.backups IS 'Backup attempts: result, bundle file name, size and SHA-256 (metadata only)';

-- ---- 3. Grants ----------------------------------------------------------------------
GRANT SELECT ON ops.backups TO health_web_read;
