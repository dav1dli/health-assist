-- =====================================================================================
-- 003_profile_without_muscle_mass.sql — muscle mass leaves the profile
-- =====================================================================================
-- Runs as health_migrator inside one transaction started by the migration runner.
--
-- Muscle mass is a body measurement over time, not an attribute of the person
-- (wellbeing.md §8). It will be stored as a wellbeing observation
-- (body_composition.muscle_mass) once manual measurements exist. The per-day profile
-- table held no data in the legacy system, so it is removed with its write function,
-- its grants (dropped with the objects) and its advisory lock registry entry.
--
-- Safety: the migration refuses to run when the table holds rows, so no recorded value
-- is ever dropped silently. Move such rows to measurements first.
--
-- Bundles: this changes the set of carried tables (one disappears). Bundles keep the
-- 001_baseline layout for every other table; bundle/archive.py lists this file in
-- TABLE_REMOVING_MIGRATIONS. Export from a database at this version omits the table;
-- loading a 001-layout bundle requires its profile.muscle_mass_entries member to be empty.

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM profile.muscle_mass_entries) THEN
        RAISE EXCEPTION 'profile.muscle_mass_entries holds rows; refusing to drop recorded muscle mass values'
            USING ERRCODE = '55000';
    END IF;
END
$$;

DROP FUNCTION profile.add_muscle_mass(TEXT, DATE, NUMERIC, BIGINT, TEXT);
DROP TABLE profile.muscle_mass_entries;
DELETE FROM ops.lock_ids WHERE name = 'profile_muscle_mass';

COMMENT ON SCHEMA profile IS 'Per-subject, append-only, revisioned profile: birth date, height, activity goals';
