"""Legacy (migrations 001-034) to baseline mapping, as SQL (docs/migration/legacy-mapping.md).

One SELECT per carried baseline table. Each SELECT reads the legacy database and returns
exactly the baseline columns, in baseline column order, so its COPY output can be loaded
into the baseline unchanged. The token $SUBJECT stands for the bundle subject literal:
every legacy row belongs to subject 'local', and the bundle writes it as 'default' (the
loader maps it to the target subject).

PREFLIGHT lists the rules the baseline adds over the legacy schema. The exporter counts
violating rows before writing anything and stops with a structural report instead of
truncating or rewriting data. The baseline's own constraints remain the final check at load.
"""

LEGACY_SUBJECT = "local"
BUNDLE_SUBJECT = "default"

# Legacy quality_flags vocabulary accepted by wellbeing.valid_flags() (legacy-mapping §1.3).
FLAG_VOCABULARY = (
    "partial", "overlap_resolved", "tie_averaged", "offset_assumed", "split_at_midnight",
    "unit_defaulted", "conflicting_snapshots", "missing_or_invalid_source_value",
    "source_merged_fields", "source_merged_steps", "source_merged_calorie",
)

# quality_flags JSONB array (in order) plus 'partial' when partial=true (§1.3).
_FLAGS = """ARRAY(SELECT f.e FROM jsonb_array_elements_text({t}.quality_flags) WITH ORDINALITY AS f(e, n) ORDER BY f.n)
       || CASE WHEN {partial} AND NOT {t}.quality_flags ? 'partial' THEN ARRAY['partial'] ELSE ARRAY[]::text[] END"""


def _flags(alias, partial_column=True):
    partial = f"{alias}.partial" if partial_column else "false"
    return _FLAGS.format(t=alias, partial=partial)


# Canonical unit of an activity metric (§4.2).
_ACTIVITY_UNIT = "CASE {t}.metric WHEN 'move' THEN 'kcal' WHEN 'exercise' THEN 'min' WHEN 'steps' THEN 'count' END"

MAPPINGS = {
    # ---- health --------------------------------------------------------------------------
    # import_runs gain the subject.
    "health.import_runs": """
        SELECT r.id, $SUBJECT AS subject_key, r.started_at, r.completed_at, r.status, r.summary
          FROM health.import_runs r ORDER BY r.id""",

    # source_files gain the subject; import_run_id is NULL (legacy had no link).
    "health.source_files": """
        SELECT f.id, $SUBJECT AS subject_key, f.path, f.sha256, f.bytes, f.kind, f.imported_at,
               f.evidence_domain, f.ingest_source, f.source_status, f.duplicate_of, f.source_error,
               f.record_count, NULL::bigint AS import_run_id
          FROM health.source_files f ORDER BY f.id""",

    # source_records: all columns verbatim (timezone_name stays raw text).
    "health.source_records": """
        SELECT r.id, $SUBJECT AS subject_key, r.source_file_id, r.record_key, r.record_hash, r.type_code,
               r.device_code, r.source_code, r.source_version, r.collection_date, r.collection_local,
               r.timezone_name, r.start_at, r.end_at, r.time_precision, r.payload, r.record_index,
               r.native_id, r.record_version, r.start_epoch_ms, r.end_epoch_ms
          FROM health.source_records r ORDER BY r.id""",

    # observations: all columns verbatim, including qualifier, origin, raw unit and flags JSONB.
    "health.observations": """
        SELECT o.id, $SUBJECT AS subject_key, o.semantic_key, o.metric, o.value_num, o.value_text,
               o.qualifier, o.unit, o.raw_unit, o.unit_status, o.origin, o.quality_status,
               o.reference_text, o.collection_date, o.collection_local, o.timezone_name, o.start_at,
               o.end_at, o.time_precision, o.is_preferred, o.device_code, o.source_code, o.flags,
               o.evidence_domain, o.ingest_source, o.series_key, o.version, o.start_epoch_ms,
               o.end_epoch_ms
          FROM health.observations o ORDER BY o.id""",

    # observation_sources gain the subject (same on both sides).
    "health.observation_sources": """
        SELECT s.observation_id, s.record_id, $SUBJECT AS subject_key
          FROM health.observation_sources s ORDER BY s.observation_id, s.record_id""",

    # quality_issues: a scalar detail is wrapped as {"value": <scalar>}.
    "health.quality_issues": """
        SELECT q.issue_key, $SUBJECT AS subject_key, q.source_file_id, q.record_id, q.code,
               CASE WHEN jsonb_typeof(q.detail) IN ('object', 'array') THEN q.detail
                    ELSE jsonb_build_object('value', q.detail) END AS detail,
               q.evidence_domain, q.ingest_source
          FROM health.quality_issues q ORDER BY q.issue_key""",

    "health.documents": """
        SELECT d.id, $SUBJECT AS subject_key, d.source_file_id, d.kind, d.content, d.trust_note, d.updated_at
          FROM health.documents d ORDER BY d.id""",

    # ---- intake --------------------------------------------------------------------------
    "intake.documents": """
        SELECT d.id, $SUBJECT AS subject_key, d.sha256, d.filename, d.media_type, d.original, d.pages,
               d.extraction_method, d.received_at
          FROM intake.documents d ORDER BY d.received_at, d.id""",

    "intake.proposals": """
        SELECT p.document_id, p.revision, $SUBJECT AS subject_key, p.sha256, p.payload, p.created_at
          FROM intake.proposals p ORDER BY p.document_id, p.revision""",

    "intake.decisions": """
        SELECT d.id, d.document_id, d.revision, $SUBJECT AS subject_key, d.proposal_sha256, d.decision,
               d.reviewer, d.reason, d.clarifications_acknowledged, d.decided_at
          FROM intake.decisions d ORDER BY d.id""",

    "intake.review_cards": """
        SELECT c.id, c.document_id, c.revision, $SUBJECT AS subject_key, c.source_sha256,
               c.proposal_sha256, c.telegram_user_id, c.created_at, c.expires_at
          FROM intake.review_cards c ORDER BY c.created_at, c.id""",

    "intake.review_intents": """
        SELECT i.id, i.card_id, $SUBJECT AS subject_key, i.choice, i.telegram_user_id, i.created_at
          FROM intake.review_intents i ORDER BY i.id""",

    # ---- health: filed intake results --------------------------------------------------
    "health.accepted_intakes": """
        SELECT a.document_id, $SUBJECT AS subject_key, a.revision, a.proposal_sha256, a.source_file_id,
               a.decision_id, a.payload
          FROM health.accepted_intakes a ORDER BY a.decision_id""",

    "health.medication_orders": """
        SELECT m.id, m.document_id, $SUBJECT AS subject_key, m.drug_name, m.strength, m.formulation,
               m.dose, m.route, m.schedule_text, m.start_date, m.end_date, m.indication_text,
               m.indication_source, m.evidence
          FROM health.medication_orders m ORDER BY m.id""",

    "health.pharmacy_sales": """
        SELECT s.document_id, $SUBJECT AS subject_key, s.sale_date, s.pharmacy_name, s.currency,
               s.currency_source, s.total_price, s.evidence
          FROM health.pharmacy_sales s ORDER BY s.document_id""",

    "health.pharmacy_items": """
        SELECT i.id, i.document_id, $SUBJECT AS subject_key, i.product_name, i.quantity, i.unit_price,
               i.line_total, i.evidence
          FROM health.pharmacy_items i ORDER BY i.id""",

    "health.intake_laboratory_results": """
        SELECT l.id, l.document_id, $SUBJECT AS subject_key, l.test_name, l.collection_date,
               l.result_text, l.unit, l.reference_text, l.specimen, l.method, l.laboratory,
               l.accession, l.evidence
          FROM health.intake_laboratory_results l ORDER BY l.id""",

    "health.document_deletions": """
        SELECT d.document_id, $SUBJECT AS subject_key, d.filed_document_id, d.source_file_id,
               d.source_sha256, d.deleted_by, d.reason, d.deleted_at
          FROM health.document_deletions d ORDER BY d.deleted_at, d.document_id""",

    # ---- assay: global definitions, copied unchanged --------------------------------------
    "assay.mapping_versions": """
        SELECT v.mapping_id, v.version, v.proposal_sha256, v.payload, v.evidence_result_id,
               v.proposed_by, v.proposed_at
          FROM assay.mapping_versions v ORDER BY v.mapping_id, v.version""",

    "assay.mapping_decisions": """
        SELECT d.mapping_id, d.version, d.proposal_sha256, d.decision, d.reviewer, d.reason, d.decided_at
          FROM assay.mapping_decisions d ORDER BY d.mapping_id, d.version""",

    "assay.mapping_revocations": """
        SELECT r.mapping_id, r.version, r.reviewer, r.reason, r.revoked_at
          FROM assay.mapping_revocations r ORDER BY r.mapping_id, r.version""",

    "assay.result_applications": """
        SELECT a.id, a.result_id, a.mapping_id, a.version, a.proposal_sha256, a.result_sha256,
               a.reviewer, a.reason, a.applied_at
          FROM assay.result_applications a ORDER BY a.applied_at, a.id""",

    "assay.application_revocations": """
        SELECT r.application_id, r.reviewer, r.reason, r.revoked_at
          FROM assay.application_revocations r ORDER BY r.revoked_at, r.application_id""",

    # ---- wellbeing_profile -> profile (revisions kept, NULL values = cleared) ------------
    "profile.entries": """
        SELECT e.revision, $SUBJECT AS subject_key, e.kind, e.birth_date, e.height_cm, e.effective_date,
               e.recorded_at, e.recorded_by
          FROM wellbeing_profile.entries e ORDER BY e.revision""",

    "profile.muscle_mass_entries": """
        SELECT e.revision, $SUBJECT AS subject_key, e.measured_day, e.mass_kg, e.recorded_at, e.recorded_by
          FROM wellbeing_profile.muscle_mass_entries e ORDER BY e.revision""",

    "profile.activity_goal_entries": """
        SELECT e.revision, $SUBJECT AS subject_key, e.move_kcal, e.steps, e.recorded_at, e.recorded_by
          FROM wellbeing_profile.activity_goal_entries e ORDER BY e.revision""",

    # ---- wellbeing_stats -> wellbeing: primary activity data ----------------------------
    # mapping_version -> method_version; unit_basis source-confirmed -> source,
    # operator-approved -> default (§1.2).
    "wellbeing.activity_sources": """
        SELECT $SUBJECT AS subject_key, s.source_key, s.device_code, s.source_code,
               s.mapping_version AS method_version,
               CASE s.unit_basis WHEN 'source-confirmed' THEN 'source'
                                 WHEN 'operator-approved' THEN 'default' END AS unit_basis
          FROM wellbeing_stats.activity_sources s ORDER BY s.source_key""",

    # activity_day -> day, value -> value_num, unit from metric, partial + quality_flags -> flags.
    "wellbeing.activity_days": f"""
        SELECT $SUBJECT AS subject_key, d.source_key, d.activity_day AS day, d.metric,
               {_ACTIVITY_UNIT.format(t='d')} AS unit, d.value AS value_num, d.unavailable_reason,
               {_flags('d')} AS flags,
               d.refreshed_at
          FROM wellbeing_stats.activity_days d ORDER BY d.source_key, d.activity_day, d.metric""",

    "wellbeing.activity_day_evidence": """
        SELECT $SUBJECT AS subject_key, e.source_key, e.activity_day AS day, e.metric, e.record_id
          FROM wellbeing_stats.activity_day_evidence e
         ORDER BY e.source_key, e.activity_day, e.metric, e.record_id""",

    # Hourly rows: device offsets are already minutes (copied, offset_assumed=false);
    # method_version copied as is (may be the backfill value 'activity-v1').
    "wellbeing.activity_hours": f"""
        SELECT $SUBJECT AS subject_key, h.source_key, h.method_version, h.activity_day AS day, h.metric,
               h.start_at, h.end_at, h.utc_offset_minutes, false AS offset_assumed,
               {_ACTIVITY_UNIT.format(t='h')} AS unit, h.value AS value_num, h.record_id,
               {_flags('h')} AS flags
          FROM wellbeing_stats.activity_hours h
         ORDER BY h.source_key, h.activity_day, h.metric, h.start_at""",

    # Evidence gains method_version from its parent hour (legacy PK has no method).
    "wellbeing.activity_hour_evidence": """
        SELECT $SUBJECT AS subject_key, e.source_key, h.method_version, e.activity_day AS day, e.metric,
               e.start_at, e.record_id
          FROM wellbeing_stats.activity_hour_evidence e
          JOIN wellbeing_stats.activity_hours h
            ON (h.subject_key, h.source_key, h.activity_day, h.metric, h.start_at)
             = (e.subject_key, e.source_key, e.activity_day, e.metric, e.start_at)
         ORDER BY e.source_key, e.activity_day, e.metric, e.start_at, e.record_id""",

    # Workouts have no partial column; quality_flags -> flags.
    "wellbeing.activity_workouts": f"""
        SELECT $SUBJECT AS subject_key, w.source_key, w.workout_key, w.activity_day AS day, w.start_at,
               w.end_at, w.utc_offset_minutes, false AS offset_assumed, w.activity, w.duration_ms,
               w.calories_kcal, w.steps, w.distance_m, w.average_pulse, w.raw_values, w.record_id,
               {_flags('w', partial_column=False)} AS flags
          FROM wellbeing_stats.activity_workouts w ORDER BY w.source_key, w.workout_key""",

    "wellbeing.activity_workout_evidence": """
        SELECT $SUBJECT AS subject_key, e.source_key, e.workout_key, e.record_id
          FROM wellbeing_stats.activity_workout_evidence e
         ORDER BY e.source_key, e.workout_key, e.record_id""",

    "wellbeing.workout_heart_rate": """
        SELECT $SUBJECT AS subject_key, w.source_key, w.workout_key, w.method_version, w.record_id,
               w.source_lines, w.samples, w.excluded_count
          FROM wellbeing_stats.workout_heart_rate w ORDER BY w.source_key, w.workout_key""",

    # Import fingerprints gain the subject.
    "wellbeing.activity_imports": """
        SELECT $SUBJECT AS subject_key, i.bundle_sha256, i.method_version, i.imported_at, i.counts
          FROM wellbeing_stats.activity_imports i ORDER BY i.imported_at, i.bundle_sha256""",

    "wellbeing.activity_hour_imports": """
        SELECT $SUBJECT AS subject_key, i.bundle_sha256, i.method_version, i.imported_at, i.counts
          FROM wellbeing_stats.activity_hour_imports i ORDER BY i.imported_at, i.bundle_sha256""",

    "wellbeing.workout_heart_rate_imports": """
        SELECT $SUBJECT AS subject_key, i.bundle_sha256, i.imported_at, i.counts
          FROM wellbeing_stats.workout_heart_rate_imports i ORDER BY i.imported_at, i.bundle_sha256""",

    # ---- ops: job history ----------------------------------------------------------------
    # Kinds renamed (validate_medical -> validate_clinical, import_medical -> import_clinical);
    # legacy jobs were system-wide (subject NULL) and had no params.
    "ops.jobs": """
        SELECT j.id,
               CASE j.kind WHEN 'database_check' THEN 'database_check'
                           WHEN 'validate_medical' THEN 'validate_clinical'
                           WHEN 'import_medical' THEN 'import_clinical' END AS kind,
               NULL::text AS subject_key, '{}'::jsonb AS params, j.state, j.requested_by, j.reason,
               j.requested_at, j.started_at, j.finished_at, j.error_code
          FROM ops.jobs j ORDER BY j.requested_at, j.id""",

    "ops.job_events": """
        SELECT e.id, e.job_id, e.event, e.actor, e.reason, e.created_at
          FROM ops.job_events e ORDER BY e.id""",
}


def mapping_sql(table):
    """The legacy SELECT for one baseline table, with the bundle subject filled in."""
    return MAPPINGS[table].replace("$SUBJECT", f"'{BUNDLE_SUBJECT}'::text").strip()


# ---- Preflight: rules the baseline adds (legacy-mapping §1 "New CHECKs") --------------
# (legacy table, description, predicate every row must satisfy). NULL-safe: a row
# violates the rule unless the predicate is TRUE.

def _len(column, low, high):
    return f"({column} IS NULL OR length({column}) BETWEEN {low} AND {high})"


def _json(column, types, limit):
    kinds = ", ".join(f"'{t}'" for t in types)
    return f"(jsonb_typeof({column}) IN ({kinds}) AND octet_length({column}::text) <= {limit})"


_SLUG = "'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,99}$'"
_FLAG_ARRAY = "ARRAY[" + ", ".join(f"'{f}'" for f in FLAG_VOCABULARY) + "]::text[]"
_FLAGS_OK = (f"(jsonb_typeof(quality_flags) = 'array' AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(quality_flags) x "
             f"WHERE jsonb_typeof(x) <> 'string' OR NOT (x #>> '{{}}') = ANY ({_FLAG_ARRAY})))")
_SUBJECT_OK = f"subject_key = '{LEGACY_SUBJECT}'"

PREFLIGHT = (
    # Every subject-owned legacy row must belong to the single legacy subject.
    *((table, "subject is the legacy subject", _SUBJECT_OK) for table in (
        "health.source_records", "health.observations", "health.documents",
        "wellbeing_profile.entries", "wellbeing_profile.muscle_mass_entries",
        "wellbeing_profile.activity_goal_entries", "wellbeing_stats.activity_sources",
        "wellbeing_stats.activity_days", "wellbeing_stats.activity_day_evidence",
        "wellbeing_stats.activity_hours", "wellbeing_stats.activity_hour_evidence",
        "wellbeing_stats.activity_workouts", "wellbeing_stats.activity_workout_evidence",
        "wellbeing_stats.workout_heart_rate")),
    ("health.import_runs", "summary object <= 64 KiB", _json("summary", ["object"], 65536)),
    ("health.import_runs", "completed_at >= started_at", "(completed_at IS NULL OR completed_at >= started_at)"),
    ("health.source_files", "kind is printable text <= 200, source_status is a slug",
     f"kind ~ '^[^[:cntrl:]]{{1,200}}$' AND kind = btrim(kind) AND source_status ~ {_SLUG}"),
    ("health.source_files", "path, duplicate_of, source_error lengths",
     f"{_len('path', 1, 1024)} AND {_len('duplicate_of', 0, 1024)} AND {_len('source_error', 0, 2000)}"),
    ("health.source_records", "payload object/array <= 1 MiB", _json("payload", ["object", "array"], 1048576)),
    ("health.source_records", "text lengths",
     f"{_len('record_key', 1, 500)} AND {_len('type_code', 1, 200)} AND {_len('device_code', 0, 200)} "
     f"AND {_len('source_code', 0, 200)} AND {_len('source_version', 0, 200)} AND {_len('timezone_name', 0, 64)} "
     f"AND {_len('native_id', 0, 500)}"),
    ("health.observations", "flags object/array <= 16 KiB", _json("flags", ["object", "array"], 16384)),
    ("health.observations", "text lengths",
     f"length(metric) <= 200 AND {_len('value_text', 0, 10000)} AND {_len('unit', 0, 100)} "
     f"AND {_len('raw_unit', 0, 100)} AND {_len('reference_text', 0, 2000)} AND {_len('timezone_name', 0, 64)} "
     f"AND {_len('device_code', 0, 200)} AND {_len('source_code', 0, 200)} AND {_len('series_key', 0, 200)}"),
    ("health.quality_issues", "detail <= 16 KiB (after wrapping scalars)",
     "octet_length((CASE WHEN jsonb_typeof(detail) IN ('object', 'array') THEN detail "
     "ELSE jsonb_build_object('value', detail) END)::text) <= 16384 AND length(code) BETWEEN 1 AND 200"),
    ("health.documents", "kind slug, trust note and content size",
     f"kind ~ {_SLUG} AND {_len('trust_note', 1, 2000)} AND octet_length(content) <= 10485760"),
    ("intake.documents", "filename, extraction method and pages size",
     f"{_len('filename', 1, 255)} AND {_len('extraction_method', 1, 100)} AND octet_length(pages::text) <= 2097152"),
    ("intake.proposals", "payload object <= 256 KiB", _json("payload", ["object"], 262144)),
    ("health.accepted_intakes", "payload object <= 256 KiB", _json("payload", ["object"], 262144)),
    ("health.medication_orders", "text lengths and evidence <= 64 KiB",
     f"{_len('drug_name', 0, 500)} AND {_len('strength', 0, 500)} AND {_len('formulation', 0, 500)} "
     f"AND {_len('dose', 0, 500)} AND {_len('route', 0, 500)} AND {_len('schedule_text', 0, 2000)} "
     f"AND {_len('indication_text', 0, 2000)} AND {_json('evidence', ['object'], 65536)}"),
    ("health.pharmacy_sales", "pharmacy name and evidence <= 64 KiB",
     f"{_len('pharmacy_name', 0, 500)} AND {_json('evidence', ['object'], 65536)}"),
    ("health.pharmacy_items", "product name and evidence <= 64 KiB",
     f"{_len('product_name', 0, 500)} AND {_json('evidence', ['object'], 65536)}"),
    ("health.intake_laboratory_results", "text lengths and evidence <= 64 KiB",
     f"{_len('test_name', 0, 500)} AND {_len('result_text', 0, 2000)} AND {_len('unit', 0, 200)} "
     f"AND {_len('reference_text', 0, 2000)} AND {_json('evidence', ['object'], 65536)}"),
    ("wellbeing_stats.activity_sources", "known unit_basis", "unit_basis IN ('source-confirmed', 'operator-approved')"),
    ("wellbeing_stats.activity_days", "known quality flags", _FLAGS_OK),
    ("wellbeing_stats.activity_hours", "known quality flags", _FLAGS_OK),
    ("wellbeing_stats.activity_workouts", "known quality flags", _FLAGS_OK),
    ("wellbeing_stats.activity_workouts", "raw_values object <= 64 KiB", _json("raw_values", ["object"], 65536)),
    ("wellbeing_stats.workout_heart_rate", "source_lines and samples arrays <= 1 MiB",
     f"{_json('source_lines', ['array'], 1048576)} AND {_json('samples', ['array'], 1048576)}"),
    ("wellbeing_stats.activity_imports", "counts object <= 16 KiB", _json("counts", ["object"], 16384)),
    ("wellbeing_stats.activity_hour_imports", "counts object <= 16 KiB", _json("counts", ["object"], 16384)),
    ("wellbeing_stats.workout_heart_rate_imports", "counts object <= 16 KiB", _json("counts", ["object"], 16384)),
    ("ops.jobs", "known job kind", "kind IN ('database_check', 'validate_medical', 'import_medical')"),
)


def preflight_sql(table, predicate):
    return f"SELECT count(*) FROM {table} WHERE ({predicate}) IS NOT TRUE"
