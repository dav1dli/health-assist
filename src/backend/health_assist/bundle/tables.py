"""Which tables a bundle carries, in foreign-key load order (data-model.md §7).

Derived wellbeing tables (sleep, weight, blood pressure, heart rate) are never carried:
the stats refresh rebuilds them from the carried evidence after a load.
"""

# Primary data carried by every bundle, parents before children.
CARRIED_TABLES = (
    "health.import_runs",
    "health.source_files",
    "health.source_records",
    "health.observations",
    "health.observation_sources",
    "health.quality_issues",
    "health.documents",
    "intake.uploads",
    "intake.documents",
    "intake.proposals",
    "intake.draft_requests",
    "intake.draft_answers",
    "intake.transcriptions",
    "intake.events",
    "intake.decisions",
    "intake.review_cards",
    "intake.review_intents",
    "health.accepted_intakes",
    "health.medication_orders",
    "health.pharmacy_sales",
    "health.pharmacy_items",
    "health.intake_laboratory_results",
    "health.document_deletions",
    "assay.mapping_versions",
    "assay.mapping_decisions",
    "assay.mapping_revocations",
    "assay.result_applications",
    "assay.application_revocations",
    "assay.metric_links",
    "profile.entries",
    "profile.muscle_mass_entries",
    "profile.activity_goal_entries",
    "profile.attributes",
    "wellbeing.activity_sources",
    "wellbeing.activity_days",
    "wellbeing.activity_day_evidence",
    "wellbeing.activity_hours",
    "wellbeing.activity_hour_evidence",
    "wellbeing.activity_workouts",
    "wellbeing.activity_workout_evidence",
    "wellbeing.workout_heart_rate",
    "wellbeing.activity_imports",
    "wellbeing.activity_hour_imports",
    "wellbeing.workout_heart_rate_imports",
    "device_sync.settings",
    "device_sync.connections",
    "device_sync.connection_events",
    "device_sync.batches",
    "device_sync.batch_imports",
    "device_sync.rebuild_days",
    "ops.jobs",
    "ops.job_events",
)

# Carried by SCHEMA (001_baseline) bundles but removed from the database by a later
# migration (archive.TABLE_REMOVING_MIGRATIONS): table -> migration that removed it.
REMOVED_TABLES = {
    "profile.muscle_mass_entries": "003_profile_without_muscle_mass",
}

# Carried tables added by a migration after 001_baseline (archive.TABLE_ADDING_MIGRATIONS):
# table -> migration that added it. A bundle without them still loads (they stay empty);
# a database before that migration exports without them.
ADDED_TABLES = {
    "intake.uploads": "007_intake_write",
    "intake.draft_requests": "007_intake_write",
    "intake.events": "007_intake_write",
    "intake.transcriptions": "009_intake_transcriptions",
    "access.chat_links": "010_intake_chat",
    "assay.metric_links": "011_assay_write",
    "profile.attributes": "012_profile_sex_waist",
    "intake.draft_answers": "013_intake_answers",
    "device_sync.settings": "014_device_sync",
    "device_sync.connections": "014_device_sync",
    "device_sync.connection_events": "014_device_sync",
    "device_sync.batches": "014_device_sync",
    "device_sync.batch_imports": "015_device_sync_import",
    "device_sync.rebuild_days": "016_device_sync_rebuild",
}

# Subjects are upserted (the baseline seeds 'default'), not required to be empty.
SUBJECTS_TABLE = "health.subjects"

# Web principals: empty after a legacy load, but part of a backup of a running system.
ACCESS_TABLES = ("access.principals", "access.principal_events", "access.chat_links")

# Every table a bundle may contain, in load order.
LOAD_ORDER = (SUBJECTS_TABLE,) + CARRIED_TABLES + ACCESS_TABLES

# A new-schema export ("health-assist" source) carries all of them.
NEW_SCHEMA_EXPORT = LOAD_ORDER

# Tables that must be empty in the target before a load.
MUST_BE_EMPTY = CARRIED_TABLES + ACCESS_TABLES
