-- =====================================================================================
-- 011_assay_write.sql — assay mapping write path and links of imported metric keys
-- =====================================================================================
-- Runs as health_migrator inside one transaction started by the migration runner.
-- Design: docs/spec/clinical-stats.md §3.
--
-- 1. assay.metric_links: an imported observation metric key linked to a canonical (panel)
--    metric, so its observations join that metric's series. Global, like mappings; revoked
--    links are kept.
-- 2. Writers (health_web_write, lock assay_review): create_mapping (version 1, approved by the
--    person who maps), apply_mapping (one accepted intake lab line, bound to its fingerprint;
--    idempotent), revoke_mapping, link_metric, unlink_metric. Fingerprints and the payload hash
--    are computed by the application (health_assist.assay_mapping, the same encoding the read
--    path verifies); the functions check the bindings and that the line is accepted, not deleted,
--    and matches the mapping context.
--
-- Bundles: assay.metric_links is a new carried table (TABLE_ADDING_MIGRATIONS); no column of an
-- existing carried table changes.

-- ---- 1. Metric links --------------------------------------------------------------------------------
CREATE TABLE assay.metric_links (
    id                 BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    observation_metric TEXT NOT NULL CHECK (observation_metric ~ '^[a-z][a-z0-9_.]*$' AND length(observation_metric) <= 200),
    canonical_metric   TEXT NOT NULL CHECK (canonical_metric ~ '^[a-z][a-z0-9_.]*$' AND length(canonical_metric) <= 200),
    reason             TEXT NOT NULL CHECK (length(btrim(reason)) BETWEEN 5 AND 2000),
    created_by         TEXT NOT NULL CHECK (length(created_by) BETWEEN 1 AND 320),
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_by         TEXT CHECK (length(revoked_by) BETWEEN 1 AND 320),
    revoke_reason      TEXT CHECK (length(btrim(revoke_reason)) BETWEEN 5 AND 2000),
    revoked_at         TIMESTAMPTZ,
    CHECK (observation_metric <> canonical_metric),
    CHECK ((revoked_at IS NULL) = (revoked_by IS NULL) AND (revoked_at IS NULL) = (revoke_reason IS NULL))
);
COMMENT ON TABLE assay.metric_links IS 'Imported observation metric key linked to a canonical metric (revoked links kept)';
CREATE UNIQUE INDEX metric_links_active ON assay.metric_links (observation_metric) WHERE revoked_at IS NULL;

-- ---- 2. Writers -----------------------------------------------------------------------------------
CREATE FUNCTION assay.check_text(p_actor TEXT, p_reason TEXT) RETURNS void
    LANGUAGE plpgsql IMMUTABLE SET search_path = pg_catalog
AS $$
BEGIN
    IF p_actor IS NULL OR length(p_actor) NOT BETWEEN 1 AND 320 THEN
        RAISE EXCEPTION 'invalid actor' USING ERRCODE = '22023';
    END IF;
    IF p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 5 AND 2000 THEN
        RAISE EXCEPTION 'a reason of 5 to 2000 characters is required' USING ERRCODE = '22023';
    END IF;
END
$$;

-- An accepted, clinical, not deleted intake lab line of the subject (internal).
CREATE FUNCTION assay.accepted_line(p_result_id BIGINT, p_subject_key TEXT) RETURNS health.intake_laboratory_results
    LANGUAGE plpgsql STABLE
    SET search_path = pg_catalog, assay
AS $$
DECLARE v_row health.intake_laboratory_results;
BEGIN
    SELECT r.* INTO v_row FROM health.intake_laboratory_results r
      JOIN health.accepted_intakes a ON a.document_id = r.document_id AND a.subject_key = r.subject_key
     WHERE r.id = p_result_id AND r.subject_key = p_subject_key
       AND NOT EXISTS (SELECT 1 FROM health.document_deletions x WHERE x.document_id = r.document_id);
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such accepted lab result' USING ERRCODE = '22023';
    END IF;
    RETURN v_row;
END
$$;

-- The line's context equals the mapping context exactly (null is not a wildcard).
CREATE FUNCTION assay.context_matches(p_context JSONB, p_line health.intake_laboratory_results) RETURNS BOOLEAN
    LANGUAGE sql IMMUTABLE SET search_path = pg_catalog
AS $$
    SELECT jsonb_typeof(p_context) = 'object'
       AND NOT EXISTS (SELECT 1 FROM jsonb_object_keys(p_context) k
                        WHERE k NOT IN ('alias', 'unit', 'specimen', 'method', 'laboratory', 'reference_text'))
       AND p_context ->> 'alias' IS NOT DISTINCT FROM p_line.test_name
       AND p_context ->> 'unit' IS NOT DISTINCT FROM p_line.unit
       AND p_context ->> 'specimen' IS NOT DISTINCT FROM p_line.specimen
       AND p_context ->> 'method' IS NOT DISTINCT FROM p_line.method
       AND p_context ->> 'laboratory' IS NOT DISTINCT FROM p_line.laboratory
       AND p_context ->> 'reference_text' IS NOT DISTINCT FROM p_line.reference_text
$$;

-- Create an approved mapping (version 1) from its evidence line. Idempotent by mapping id.
CREATE FUNCTION assay.create_mapping(p_mapping_id UUID, p_subject_key TEXT, p_payload JSONB, p_proposal_sha256 TEXT,
                                     p_evidence_result_id BIGINT, p_reason TEXT, p_actor TEXT) RETURNS INTEGER
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, assay
AS $$
DECLARE v_line health.intake_laboratory_results;
BEGIN
    PERFORM assay.check_text(p_actor, p_reason);
    IF p_mapping_id IS NULL OR p_payload IS NULL OR jsonb_typeof(p_payload) <> 'object'
       OR coalesce(p_payload ->> 'canonical_metric', '') !~ '^[a-z][a-z0-9_.]*$'
       OR length(p_payload ->> 'canonical_metric') > 200
       OR coalesce(p_payload ->> 'evidence_result_sha256', '') !~ '^[a-f0-9]{64}$'
       OR coalesce(p_proposal_sha256, '') !~ '^[a-f0-9]{64}$' THEN
        RAISE EXCEPTION 'invalid mapping' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('assay_review'));
    IF EXISTS (SELECT 1 FROM assay.mapping_versions v WHERE v.mapping_id = p_mapping_id) THEN
        IF NOT EXISTS (SELECT 1 FROM assay.mapping_versions v WHERE v.mapping_id = p_mapping_id AND v.version = 1
                          AND v.proposal_sha256 = p_proposal_sha256) THEN
            RAISE EXCEPTION 'mapping identity conflict' USING ERRCODE = '23505';
        END IF;
        RETURN 1;
    END IF;
    v_line := assay.accepted_line(p_evidence_result_id, p_subject_key);
    IF NOT assay.context_matches(p_payload -> 'context', v_line) THEN
        RAISE EXCEPTION 'the evidence line does not match the mapping context' USING ERRCODE = '22023';
    END IF;
    INSERT INTO assay.mapping_versions (mapping_id, version, proposal_sha256, payload, evidence_result_id, proposed_by)
    VALUES (p_mapping_id, 1, p_proposal_sha256, p_payload, p_evidence_result_id, p_actor);
    INSERT INTO assay.mapping_decisions (mapping_id, version, proposal_sha256, decision, reviewer, reason)
    VALUES (p_mapping_id, 1, p_proposal_sha256, 'approve', p_actor, btrim(p_reason));
    RETURN 1;
END
$$;

-- Apply an approved, unrevoked mapping version to one accepted line of the subject.
-- Idempotent: an existing unrevoked application of this version to this line is returned.
CREATE FUNCTION assay.apply_mapping(p_application_id UUID, p_subject_key TEXT, p_result_id BIGINT, p_mapping_id UUID,
                                    p_version INTEGER, p_result_sha256 TEXT, p_reason TEXT, p_actor TEXT) RETURNS UUID
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, assay
AS $$
DECLARE
    v_line    health.intake_laboratory_results;
    v_version assay.mapping_versions;
    v_id      UUID;
BEGIN
    PERFORM assay.check_text(p_actor, p_reason);
    IF coalesce(p_result_sha256, '') !~ '^[a-f0-9]{64}$' THEN
        RAISE EXCEPTION 'invalid result fingerprint' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(ops.lock_id('assay_review'));
    SELECT a.id INTO v_id FROM assay.result_applications a
     WHERE a.result_id = p_result_id AND a.mapping_id = p_mapping_id AND a.version = p_version
       AND NOT EXISTS (SELECT 1 FROM assay.application_revocations r WHERE r.application_id = a.id);
    IF FOUND THEN
        RETURN v_id;
    END IF;
    SELECT v.* INTO v_version FROM assay.mapping_versions v
      JOIN assay.mapping_decisions d ON d.mapping_id = v.mapping_id AND d.version = v.version AND d.decision = 'approve'
     WHERE v.mapping_id = p_mapping_id AND v.version = p_version
       AND NOT EXISTS (SELECT 1 FROM assay.mapping_revocations r WHERE r.mapping_id = v.mapping_id AND r.version = v.version);
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no approved, active mapping version' USING ERRCODE = '22023';
    END IF;
    v_line := assay.accepted_line(p_result_id, p_subject_key);
    IF NOT assay.context_matches(v_version.payload -> 'context', v_line) THEN
        RAISE EXCEPTION 'the line does not match the mapping context' USING ERRCODE = '22023';
    END IF;
    INSERT INTO assay.result_applications (id, result_id, mapping_id, version, proposal_sha256, result_sha256, reviewer, reason)
    VALUES (p_application_id, p_result_id, p_mapping_id, p_version, v_version.proposal_sha256, p_result_sha256, p_actor,
            btrim(p_reason));
    RETURN p_application_id;
END
$$;

-- Revoke an approved mapping version (its applications stop counting).
CREATE FUNCTION assay.revoke_mapping(p_mapping_id UUID, p_version INTEGER, p_reason TEXT, p_actor TEXT) RETURNS BOOLEAN
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, assay
AS $$
BEGIN
    PERFORM assay.check_text(p_actor, p_reason);
    PERFORM pg_advisory_xact_lock(ops.lock_id('assay_review'));
    IF NOT EXISTS (SELECT 1 FROM assay.mapping_decisions d WHERE d.mapping_id = p_mapping_id AND d.version = p_version
                      AND d.decision = 'approve') THEN
        RAISE EXCEPTION 'no approved mapping version' USING ERRCODE = '22023';
    END IF;
    INSERT INTO assay.mapping_revocations (mapping_id, version, reviewer, reason)
    VALUES (p_mapping_id, p_version, p_actor, btrim(p_reason))
    ON CONFLICT DO NOTHING;
    RETURN FOUND;
END
$$;

-- Link an imported observation metric key to a canonical metric (replaces an active link).
CREATE FUNCTION assay.link_metric(p_observation_metric TEXT, p_canonical_metric TEXT, p_reason TEXT, p_actor TEXT)
    RETURNS assay.metric_links
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, assay
AS $$
DECLARE v_row assay.metric_links;
BEGIN
    PERFORM assay.check_text(p_actor, p_reason);
    PERFORM pg_advisory_xact_lock(ops.lock_id('assay_review'));
    UPDATE assay.metric_links SET revoked_at = now(), revoked_by = p_actor, revoke_reason = 'replaced by a new link'
     WHERE observation_metric = p_observation_metric AND revoked_at IS NULL;
    INSERT INTO assay.metric_links (observation_metric, canonical_metric, reason, created_by)
    VALUES (p_observation_metric, p_canonical_metric, btrim(p_reason), p_actor)
    RETURNING * INTO v_row;
    RETURN v_row;
END
$$;

CREATE FUNCTION assay.unlink_metric(p_id BIGINT, p_reason TEXT, p_actor TEXT) RETURNS BOOLEAN
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, assay
AS $$
BEGIN
    PERFORM assay.check_text(p_actor, p_reason);
    PERFORM pg_advisory_xact_lock(ops.lock_id('assay_review'));
    UPDATE assay.metric_links SET revoked_at = now(), revoked_by = p_actor, revoke_reason = btrim(p_reason)
     WHERE id = p_id AND revoked_at IS NULL;
    RETURN FOUND;
END
$$;

-- ---- 3. Grants ------------------------------------------------------------------------------------
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA assay FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    assay.create_mapping(UUID, TEXT, JSONB, TEXT, BIGINT, TEXT, TEXT),
    assay.apply_mapping(UUID, TEXT, BIGINT, UUID, INTEGER, TEXT, TEXT, TEXT),
    assay.revoke_mapping(UUID, INTEGER, TEXT, TEXT),
    assay.link_metric(TEXT, TEXT, TEXT, TEXT),
    assay.unlink_metric(BIGINT, TEXT, TEXT)
  TO health_web_write;
GRANT USAGE ON SCHEMA assay TO health_web_write;
GRANT SELECT ON ALL TABLES IN SCHEMA assay TO health_web_write;
GRANT SELECT ON assay.metric_links TO health_web_read, health_agent;
GRANT SELECT ON health.intake_laboratory_results, health.accepted_intakes TO health_web_write;
