-- =====================================================================================
-- 020_sample_reads.sql — one way to read wellbeing samples; no more copies for day charts
-- =====================================================================================
-- Runs as health_migrator inside one transaction started by the migration runner.
-- Design: docs/spec/wellbeing-storage.md §5, §8 (step 1).
--
-- 1. wellbeing.samples(): every reader of samples that will later be packed by day reads
--    through it, so packed days can be added in one place.
-- 2. wellbeing.heart_rate_samples and wellbeing.spo2_samples are dropped. They were derived
--    copies of observations for the day chart, which now reads the observations themselves.
--    No observation and no daily summary changes.
--
-- Bundles: no carried table changes (LAYOUT_COMPATIBLE_MIGRATIONS); the dropped tables are
-- derived and were never carried.

-- ---- 1. Samples -----------------------------------------------------------------------------
-- Wellbeing observations of a subject, preferred or not, whose instant lies in [p_from, p_to);
-- rows without an instant: whose collection date lies in the UTC dates of that range.
-- p_metrics NULL: every metric. Bounds are required; '-infinity' and 'infinity' mean open.
-- SECURITY INVOKER and without SET on purpose: only then the planner inlines the function, and
-- the caller's own conditions reach the indexes. Every name is therefore schema-qualified.
CREATE FUNCTION wellbeing.samples(p_subject TEXT, p_metrics TEXT[], p_from TIMESTAMPTZ, p_to TIMESTAMPTZ)
    RETURNS SETOF health.observations
    LANGUAGE sql STABLE
AS $$
    SELECT o.*
      FROM health.observations o
     WHERE o.subject_key = p_subject
       AND (p_metrics IS NULL OR o.metric = ANY(p_metrics))
       AND o.evidence_domain = 'wellbeing'
       AND ((o.start_at >= p_from AND o.start_at < p_to)
            OR (o.start_at IS NULL
                AND o.collection_date >= (p_from AT TIME ZONE 'UTC')::date
                AND o.collection_date <= ((p_to - interval '1 microsecond') AT TIME ZONE 'UTC')::date))
$$;
COMMENT ON FUNCTION wellbeing.samples(TEXT, TEXT[], TIMESTAMPTZ, TIMESTAMPTZ)
    IS 'Wellbeing samples of a subject in a time range: the only read of samples that may be packed by day';

REVOKE ALL ON FUNCTION wellbeing.samples(TEXT, TEXT[], TIMESTAMPTZ, TIMESTAMPTZ) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION wellbeing.samples(TEXT, TEXT[], TIMESTAMPTZ, TIMESTAMPTZ)
    TO health_agent, health_web_read, health_stats_writer;

-- ---- 2. Copies for the day chart ----------------------------------------------------------------
DROP TABLE wellbeing.heart_rate_samples;
DROP TABLE wellbeing.spo2_samples;
DROP FUNCTION wellbeing.validate_heart_rate_sample();
DROP FUNCTION wellbeing.validate_spo2_sample();
