-- =====================================================================================
-- 006_sleep_coverage.sql — sleep day timing and stage coverage (wellbeing.md §10)
-- =====================================================================================
-- Runs as health_migrator inside one transaction started by the migration runner.
--
-- 1. wellbeing.sleep_days gains the night's timing and coverage (all nullable; rows of
--    older methods keep NULL until the next refresh, which rebuilds every night):
--      sleep_onset_at      start of the first asleep stage (deep, light, dream) of the
--                          main session ("fell asleep"); NULL without an asleep stage
--      final_wake_at       end of the last asleep stage of the main session ("woke up");
--                          later awake time is excluded
--      stage_coverage      time of the main session covered by any stage / main session
--                          length, percent 0-100 with one decimal (truncated, so a value
--                          below 80 always means the exact ratio is below 80 %)
--      main_session        ordinal (wellbeing.sleep_sessions) of the main session: most
--                          asleep time, then the longer session, then the lower ordinal
--      utc_offset_minutes  the main session's offset: the night's local clock for the
--                          onset and final wake (recorded, or the home time zone when
--                          assumed, see the day's offset_assumed flag)
-- 2. Flag vocabulary gains 'low_coverage' (stage_coverage below 80) and
--    'inputs_discarded' (inputs of the night were discarded: overlap, invalid stage, stage
--    outside its session). 'partial' stays accepted: activity rows carry it, and sleep
--    rows of older methods remain valid until refreshed. A night with stage_coverage
--    (method sleep-v6 and later) never carries 'partial', and carries 'low_coverage'
--    exactly when its coverage is below 80.
--
-- Bundles: only a derived table (never carried) changes and the flag vocabulary widens,
-- so bundles keep the 001_baseline layout (bundle/archive.py LAYOUT_COMPATIBLE_MIGRATIONS).

-- ---- 1. Night timing and stage coverage -----------------------------------------------------
ALTER TABLE wellbeing.sleep_days
    ADD COLUMN sleep_onset_at     TIMESTAMPTZ,
    ADD COLUMN final_wake_at      TIMESTAMPTZ,
    ADD COLUMN stage_coverage     NUMERIC(4,1) CHECK (stage_coverage BETWEEN 0 AND 100),
    ADD COLUMN main_session       INTEGER CHECK (main_session >= 0),
    ADD COLUMN utc_offset_minutes INTEGER CHECK (utc_offset_minutes BETWEEN -840 AND 840),
    ADD CONSTRAINT sleep_days_onset_pair CHECK ((sleep_onset_at IS NULL) = (final_wake_at IS NULL)),
    ADD CONSTRAINT sleep_days_onset_order CHECK (final_wake_at > sleep_onset_at),
    ADD CONSTRAINT sleep_days_timing_clock CHECK (sleep_onset_at IS NULL OR utc_offset_minutes IS NOT NULL),
    ADD CONSTRAINT sleep_days_coverage_flags CHECK (
        stage_coverage IS NULL
        OR (NOT ('partial' = ANY (flags)) AND ('low_coverage' = ANY (flags)) = (stage_coverage < 80)));

COMMENT ON COLUMN wellbeing.sleep_days.sleep_onset_at IS 'Fell asleep: start of the first asleep stage of the main session';
COMMENT ON COLUMN wellbeing.sleep_days.final_wake_at IS 'Woke up: end of the last asleep stage of the main session';
COMMENT ON COLUMN wellbeing.sleep_days.stage_coverage IS 'Percent of the main session covered by any stage (truncated to 0.1)';
COMMENT ON COLUMN wellbeing.sleep_days.main_session IS 'Ordinal of the main session (most asleep time, longer, lower ordinal)';
COMMENT ON COLUMN wellbeing.sleep_days.utc_offset_minutes IS 'Offset of the main session: the night''s local clock';

-- ---- 2. Flag vocabulary -----------------------------------------------------------------
-- Same signature; the CHECKs that call it keep working and accept two more flags.
CREATE OR REPLACE FUNCTION wellbeing.valid_flags(p_flags TEXT[]) RETURNS BOOLEAN
    LANGUAGE sql IMMUTABLE
    SET search_path = pg_catalog
AS $$
    SELECT p_flags IS NOT NULL
       AND array_position(p_flags, NULL) IS NULL
       AND p_flags <@ ARRAY[
           -- derivation defaults and hints (wellbeing.md §7, §10)
           'partial', 'overlap_resolved', 'tie_averaged', 'tie_resolved', 'offset_assumed', 'split_at_midnight',
           'unit_defaulted', 'low_coverage', 'inputs_discarded',
           -- activity import quality flags (legacy quality_flags vocabulary)
           'conflicting_snapshots', 'missing_or_invalid_source_value',
           'source_merged_fields', 'source_merged_steps', 'source_merged_calorie'
       ]::TEXT[]
$$;
