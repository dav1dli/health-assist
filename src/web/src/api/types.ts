// Response shapes of the backend (src/backend/health_assist/web/routers). Decimals are
// strings (exact NUMERIC text); durations are integer milliseconds; dates `YYYY-MM-DD`;
// instants ISO 8601 with offset.

import type { Role } from '../app/menu.ts';
import type { SleepSegment, SleepSession, TimingSession } from '../lib/sleep-plot.ts';

export type Decimal = string;

export type Status = { app_version: string; database: 'ok' | 'unavailable' | 'schema_empty' | 'schema_outdated'; schema_version: string | null };
export type Subject = { subject_key: string; display_name: string; is_default: boolean; home_timezone: string };
export type Me = { identity: string; auth_method: 'google' | 'local'; role: Role | null; subject: string | null; subjects?: Subject[] };

// ---- Overview -------------------------------------------------------------------------------
export type LatestLab = {
  id: number; metric: string; value_num: Decimal | null; value_text: string | null; qualifier: string; unit: string | null;
  origin: string; reference_text: string | null; date: string; time_precision: string; domain: 'clinical'; source: string;
};
export type RecentDocument = { document_id: number; filename: string; kind: string; date: string; imported_at: string; source: string; domain: 'clinical' };
type Provenance = { date: string; source_key: string; source?: string; device_code?: string; flags?: string[]; domain: 'wellbeing' };
export type ActivityRing = { value: Decimal | null; unit: string; goal: number | null };
export type ActivityDay = { date: string; source_key: string | null; domain: 'wellbeing'; move: ActivityRing; steps: ActivityRing } | null;
export type Goals = { move: number; steps: number; is_default: boolean; revision: number };
export type BodyValue = { value: Decimal; unit: string; date: string; origin: string; source: string; source_key: string; observation_id: number; domain: 'wellbeing' } | null;
export type Overview = {
  subject: string | null;
  quiet_phones: { label: string; last_upload_at: string | null }[];
  clinical: { latest_labs: LatestLab[]; recent_documents: RecentDocument[] };
  wellbeing: {
    available: boolean; today: string | null;
    weight: (Provenance & { value: Decimal; unit: string; unit_basis: string; bmi: Decimal | null; bmi_category: string | null }) | null;
    blood_pressure: (Provenance & { systolic: Decimal; diastolic: Decimal; unit: string; pulse: Decimal | null; measured_at: string; category: string | null; low: boolean | null; unavailable: string | null }) | null;
    sleep: (Provenance & SleepTimingFields & { sleep_ms: number | null; session_ms: number; session_count: number; stage_coverage: Decimal | null }) | null;
    activity: { goals: Goals | null; today: ActivityDay; yesterday: ActivityDay };
    resting_heart_rate: (Provenance & { value: Decimal; unit: string }) | null;
    spo2: (Provenance & { value: Decimal; unit: string; measured_at: string }) | null;
    body: Record<string, BodyValue> | null;
  };
};

// ---- Clinical -------------------------------------------------------------------------------
export type Coverage = {
  items: { metric: string; unit: string | null; unit_status: string; origin: string; qualifier: string; count: number; first_date: string | null; last_date: string | null; source: string }[];
  assay_items: { metric: string; unit: string | null; count: number; first_date: string | null; last_date: string | null; source: string }[];
};
export type Citation = { path: string; sha256: string; record_key: string; type_code: string; role?: string };
export type LabRow = {
  id: number; metric: string; value_num: Decimal | null; value_text: string | null; qualifier: string; unit: string | null;
  raw_unit: string | null; unit_status: string; origin: string; quality_status: string; reference_text: string | null;
  collection_date: string | null; collection_local: string | null; time_precision: string; flags: Record<string, unknown> | null;
  citations: Citation[]; source: string;
};
export type AssayRow = {
  id: number; test_name: string; collection_date: string | null; result_text: string; unit: string | null;
  reference_text: string | null; specimen: string | null; method: string | null; laboratory: string | null;
  source_path: string; document_id: string; canonical_metric: string; interpretation: string; source: string;
};
export type LabHistory = { metric: string; include_unverified: boolean; items: LabRow[]; assay_items: AssayRow[] };
export type LabSummary = {
  metric: string; statistic: string; excluded_count: number;
  items: { unit: string | null; count: number; minimum: Decimal; maximum: Decimal; sample_mean: Decimal; citations: Citation[]; citations_truncated: boolean }[];
};
export type DocumentItem = {
  document_id: number; path: string; filename: string; source_sha256: string; kind: string; updated_at: string;
  imported_at: string; display_date: string | null; record_count: number; observation_count: number; origin: string;
};
export type DocumentList = { items: DocumentItem[]; limit: number; offset: number; next_offset: number | null };
export type DocumentObservation = {
  id: number; metric: string; value_num: Decimal | null; value_text: string | null; qualifier: string; unit: string | null;
  unit_status: string; origin: string; quality_status: string; reference_text: string | null; collection_date: string | null;
  time_precision: string; record_key: string; type_code: string;
};
export type DocumentDetail = DocumentItem & {
  subject: string; trust_note: string | null; total_chars: number; text: string; offset: number; next_offset: number | null;
  truncated: boolean; original: { source: string; media_type: string } | null; observations: DocumentObservation[];
  observations_truncated: boolean;
  accepted_proposal: { upload_id: string; revision: number; proposal_sha256: string; payload: Record<string, unknown>;
    laboratory_results: Record<string, unknown>[]; medication_orders: Record<string, unknown>[] } | null;
};

// ---- Wellbeing ------------------------------------------------------------------------------
export type Source = {
  source_key: string; device_code?: string | null; source_code?: string | null; ingest_source?: string | null;
  first_day: string; last_day: string; rows: number;
};
export type BucketBase = {
  bucket_start: string; start: string; end: string; days: number; source_key: string | null; mixed_sources: boolean;
  flags?: string[];
};
export type Series<B> = {
  start: string; end: string; resolution: string; sources: Source[]; sources_truncated: boolean;
  selected_source: string | null; auto_rule: string | null; buckets: (BucketBase & B)[];
};
/** The night's clock (wellbeing.md §4.2): instants are ISO with the night's offset, `*_local`
 * is "HH:MM" on that clock; null without an asleep stage (or for a bucket of several nights). */
export type SleepTimingFields = {
  sleep_onset_at: string | null; sleep_onset_local: string | null; final_wake_at: string | null; final_wake_local: string | null;
  asleep_span_ms: number | null; utc_offset_minutes?: number | null; flag_reasons: Record<string, string>;
};
export type SleepBucket = SleepTimingFields & {
  recorded_days: number; observed_days: number; mean_sleep_ms: number | null; mean_session_ms: number | null;
  session_count: number; conflict_count: number; mean_awakening_count: Decimal | null; awakening_days: number;
  mean_asleep_span_ms: number | null; timed_days: number; mean_stage_coverage: Decimal | null; min_stage_coverage: Decimal | null;
  low_coverage_days: number; inputs_discarded_days: number;
};
export type SleepSummary = SleepTimingFields & {
  day: string; source_key: string; method_version: string; device_code: string; source_code: string; sleep_ms: number | null;
  session_ms: number; covered_ms: number; awake_ms: number; nap_ms: number; unknown_ms: number; session_count: number;
  conflict_count: number; awakening_count: number | null; boundary_variant_count: number; flags: string[]; refreshed_at: string;
  stage_coverage: Decimal | null; main_session: number | null;
  in_bed_start_at: string | null; in_bed_end_at: string | null; in_bed_start_local: string | null; in_bed_end_local: string | null;
};
export type SleepGraph = {
  day: string; source_key: string | null; summary: SleepSummary | null; sessions: SleepSession[]; main_session: number | null;
  segments: SleepSegment[]; truncated: boolean;
};
export type SleepTiming = { start: string; end: string; source_key: string | null; items: TimingSession[]; truncated: boolean };
type ViewBase = { metric: string; window: string; anchor: string; start: string; end: string; method?: string; unit?: string; resolution?: string; extent?: { minimum: Decimal; maximum: Decimal } | null };
export type SleepView = ViewBase & {
  series: Series<SleepBucket> | null; day: SleepGraph | null; comparison: Series<SleepBucket> | null; timing: SleepTiming | null;
};
export type WeightBucket = { value_num: Decimal; latest_day: string; minimum: Decimal; maximum: Decimal; sample_count: number; unit: string; unit_defaulted: boolean };
export type WeightDay = {
  day: string; source_key: string | null;
  summary: { value_num: Decimal; unit: string; unit_basis: string; raw_unit: string | null; device_code: string; source_code: string; sample_count: number; flags: string[]; refreshed_at: string; observation_id: number | null } | null;
  bmi: Decimal | null; bmi_category: string | null; bmi_unavailable: string | null; bmi_reference?: string;
  height: { height_cm: Decimal | number; effective_date: string; revision: number } | null;
  change: { previous_day: string; previous_value: Decimal; difference: Decimal; unit: string } | null;
  samples: { observation_id: number; measured_at: string; value_num: Decimal; source_unit: string | null; source_unit_status: string; origin: string }[];
  next_sample: number | null; citations?: Citation[];
};
export type WeightView = ViewBase & { series: Series<WeightBucket>; day: WeightDay | null };
export type BodyBucket = { value_num: Decimal; latest_day: string; minimum: Decimal; maximum: Decimal; unit: string; origins: string[] };
export type BodyEntry = { observation_id: number; metric: string; value_num: Decimal; unit: string; day: string; entered_by: string; entered_at: string };
export type BodyView = ViewBase & { series: Series<BodyBucket> & { metric: string; unit: string }; day: { entries: BodyEntry[] } | null; measurement: string; latest: BodyValue };
export type BpReading = {
  pair_key: string; day: string; measured_at: string; utc_offset_minutes: number; offset_assumed: boolean; device_code: string;
  systolic: Decimal; diastolic: Decimal; unit: string; systolic_basis: string; diastolic_basis: string; pulse_value: Decimal | null;
  pulse_unit: string | null; flags: string[]; category: string | null; low: boolean | null; unavailable: string | null;
  extreme?: string; difference_from_current?: Decimal;
};
export type BpBucket = {
  systolic: Decimal; diastolic: Decimal; latest_day: string; measured_at: string; sample_count: number; systolic_min: Decimal;
  systolic_max: Decimal; diastolic_min: Decimal; diastolic_max: Decimal; systolic_mean: Decimal; diastolic_mean: Decimal;
  unit: string; category: string | null; low: boolean | null; unavailable: string | null;
};
export type Band = { category: string; lower: number; lower_inclusive: boolean; upper: number | null; upper_inclusive: boolean };
export type BpReference = {
  policy: string; reference: string; note: string; minimum_age: number;
  thresholds: { category: string; systolic: number; diastolic: number | null; comparison: string }[];
  low: { systolic: number; diastolic: number; comparison: string }; bands: { systolic: Band[]; diastolic: Band[] };
};
export type BpView = ViewBase & { series: Series<BpBucket>; reference: BpReference };
export type BpDay = { day: string; source_key: string | null; count: number; measurements: BpReading[]; next_pair?: string | null; current: BpReading | null; extrema: BpReading[] };
export type RangeBucket = { minimum: Decimal; maximum: Decimal; sample_mean: Decimal; sample_count: number; excluded_count: number; unit: string; unit_defaulted: boolean };
export type RestingBucket = { mean: Decimal; minimum: Decimal; maximum: Decimal; latest: Decimal; observed_days: number };
export type SampleDay = {
  day: string; source_key: string | null;
  summary: { minimum: Decimal; maximum: Decimal; sample_mean: Decimal; sample_count: number; device_code: string; source_code: string; unit_basis: string; flags: string[] } | null;
  samples: { measured_at: string; value_num: Decimal }[]; truncated: boolean;
  resting?: { value_num: Decimal; unit: string; measured_at: string } | null;
};
export type SampleView = ViewBase & {
  series: (Series<RangeBucket> & { resting?: { sources: Source[]; selected_source: string | null; buckets: (BucketBase & RestingBucket)[] } | null }) | null;
  day: SampleDay | null;
};
export type HourBucket = { bucket_start: string; end_at: string; utc_offset_minutes: number; offset_assumed: boolean; value_num: Decimal | null; flags: string[]; local_time: string };
export type ActivityBucket = { total: Decimal | null; average: Decimal | null; observed_days: number; unavailable_days: number; workouts?: number };
export type Workout = {
  workout_key: string; activity: string; start_at: string; end_at: string; utc_offset_minutes: number; offset_assumed: boolean;
  duration_ms: number | null; calories_kcal: Decimal | null; steps: number | null; distance_m: Decimal | null;
  average_pulse: Decimal | null; pulse_basis?: string | null; flags: string[];
};
export type ActivityDayDetail = {
  day: string; source_key: string | null;
  summaries: { metric: string; unit: string; value_num: Decimal | null; unavailable_reason: string | null; flags: string[]; goal: number | null }[];
  workouts: Workout[]; reported_workouts?: number; hidden_workouts?: number; next_workout?: string | null; goals?: Goals;
};
export type ActivitySeries = Series<ActivityBucket> & {
  metric: string; unit: string; goal: number | null; goal_is_default?: boolean | null;
  summary: { total?: Decimal | null; observed_days: number; unavailable_days?: number; average?: Decimal | null;
    workouts?: number; duration_ms?: Decimal | null } | null;
  breakdown: { activity: string; workouts: number; duration_ms: Decimal | null; percentage: Decimal | null }[];
  hourly_complete: boolean | null; hourly_total?: Decimal | null; day_total?: Decimal | null; source_key?: string | null;
};
export type ActivityView = ViewBase & {
  activity_metric: string; series: ActivitySeries; day: ActivityDayDetail | null; goals: Goals; goal: number | null;
};
export type MeasurementSaved = { status: string; observation_id: number; metric: string; unit: string; day: string; value: Decimal; refresh: { queued: boolean; job_id: string | null; reason: string | null } | null };

// ---- Profile --------------------------------------------------------------------------------
export type Profile = {
  subject: string | null; display_name: string | null; is_default: boolean; home_timezone: string | null; today: string | null;
  revision: number;
  birth_date: { value: string | null; age_years: number | null; revision: number; recorded_at: string; recorded_by: string } | null;
  height: { height_cm: number | string | null; effective_date: string; revision: number; recorded_at: string; recorded_by: string } | null;
  activity_goals: { revision: number; move_kcal: number; steps: number; is_default: boolean; recorded_at: string | null; recorded_by: string | null };
  sex?: { value: 'female' | 'male' | null; revision: number; recorded_at: string; recorded_by: string } | null;
};
export type ProfileHistory = {
  table: string; revision: number; next_cursor: number | null;
  items: { revision: number; kind?: string; birth_date?: string | null; height_cm?: number | string | null; effective_date?: string | null;
    move_kcal?: number; steps?: number; recorded_at: string; recorded_by: string }[];
};

// ---- Admin ----------------------------------------------------------------------------------
export type Job = {
  id: string; kind: string; subject_key: string | null; params: Record<string, unknown>; state: string; requested_by: string;
  reason: string; requested_at: string; started_at: string | null; finished_at: string | null; error_code: string | null;
};
export type JobDetail = { job: Job; result: { result: unknown; recorded_by: string; recorded_at: string } | null;
  events: { id: number; event: string; actor: string; reason: string | null; created_at: string }[]; events_truncated: boolean };
export type SystemStatus = {
  app_version: string;
  database: { state: string; server_version: string | null; schema_version: string | null; latest_schema_file: string | null };
  migrations: { applied: string[]; pending: string[]; changed: string[]; unknown: string[] } | null;
  jobs: { active: Job[]; queue_limit: number; worker_running: boolean; kinds: string[] } | null;
  phones: { label: string; subject_key: string; created_at: string; last_upload_at: string | null; quiet: boolean }[] | null;
  backup: {
    status: 'ok' | 'failed' | 'never' | 'unknown' | string; last_backup_at: string | null; file_name: string | null;
    size_bytes: number | null; sha256: string | null; last_attempt_at: string | null; last_result: string | null;
    last_error: string | null; note?: string;
  };
};
export type DeletionPlan = {
  document_id: number; subject: string; filename: string; source_sha256: string; upload_id: string | null; revision: number | null;
  proposal_sha256: string | null; accepted: boolean; can_delete: boolean; protected_reason: string | null;
  protected_message: string | null; affected_mapped_results: number; deletion_mode: string;
};
export type Principal = {
  id: number; auth_method: string; identity: string; role: Role; subject_key: string | null; enabled: boolean;
  created_at: string; created_by: string; updated_at: string; updated_by: string;
};
export type PrincipalEvent = {
  id: number; principal_id: number; auth_method: string; identity: string; event: string; role: Role; subject_key: string | null;
  enabled: boolean; actor: string; created_at: string;
};
export type IntakeStatus = 'extracting' | 'extraction_failed' | 'draft_requested' | 'drafting' | 'draft_failed'
  | 'awaiting_draft' | 'pending' | 'needs_review' | 'rejected' | 'accepted';
export type IntakeItem = {
  document_id: string; source_sha256: string; filename: string; media_type: string; received_at: string; revision: number | null;
  proposal_sha256: string | null; title: string | null; kind: string | null; display_date: string | null; accepted: boolean;
  latest_decision: string | null; status: IntakeStatus; failure_code: string | null; draft_request_id: string | null;
  draft_status: string | null; draft_failure_code: string | null; review_intent_count: number; clarification_count: number;
};
export type Evidence = { page: number; source_text: string; uncertainties?: string[]; quote_source?: 'transcription' | null };
export type LabLine = Evidence & {
  test_name: string; collection_date?: string | null; result_text: string; unit?: string | null; reference_text?: string | null;
  specimen?: string | null; method?: string | null; laboratory?: string | null; accession?: string | null;
};
export type MedicationLine = Evidence & {
  drug_name: string; strength?: string | null; formulation?: string | null; dose?: string | null; route?: string | null;
  schedule_text?: string | null; start_date?: string | null; end_date?: string | null; indication_text?: string | null;
  indication_source?: 'explicit_document' | 'patient_reported' | 'not_documented';
};
export type PharmacyItem = Evidence & { product_name: string; quantity?: string | null; unit_price?: string | null; line_total?: string | null };
export type Pharmacy = Evidence & {
  sale_date?: string | null; pharmacy_name?: string | null; currency?: string | null;
  currency_source?: 'explicit_document' | 'default_eur' | 'ambiguous_symbol' | null; total_price?: string | null; items: PharmacyItem[];
};
export type Proposal = {
  document_type: 'laboratory' | 'prescription' | 'pharmacy_receipt' | 'other'; document_date?: string | null; title: string; summary: string;
  patient_name?: (Evidence & { name: string; normalization: string }) | null; medications: MedicationLine[]; pharmacy?: Pharmacy | null;
  laboratories: LabLine[]; clarifications: string[]; extraction_model?: string; transcription_version?: number | null;
};
export type DraftRequest = {
  id: string; base_revision: number | null; note: string | null; requested_by: string; channel: string; status: string; attempts: number;
  result_revision: number | null; failure_code: string | null; created_at: string; finished_at: string | null;
  answers?: DraftAnswer[];
};
export type IntakeEvent = { event: string; revision: number | null; actor: string; detail: Record<string, unknown>; created_at: string };
export type IntakeDetail = {
  document_id: string; source_sha256: string; filename: string; media_type: string; bytes: number; page_count: number | null;
  extraction_method: string | null; received_at: string; original_verified: boolean | null;
  status?: 'extracting' | 'extraction_failed' | 'discarded'; failure_code?: string | null; discarded?: boolean;
  accepted: { revision: number; proposal_sha256: string; source_file_id: number } | null;
  proposal: { revision: number; sha256: string; payload: Proposal; created_at: string; hash_verified: boolean } | null;
  decisions: { id: number; revision: number; decision: string; reviewer: string; reason: string; clarifications_acknowledged: boolean; decided_at: string }[];
  review_intents: { revision: number; proposal_sha256: string; choice: 'accept' | 'reject'; created_at: string; telegram_user_id: string; acts_as: string | null }[];
  draft_requests: DraftRequest[]; filed_document?: { id: number; kind: string } | null; events: IntakeEvent[];
  transcription?: TranscriptionMeta | null; revisions?: RevisionEntry[];
};
export type DraftAnswer = { question: string; answer: string };
export type FieldChange = { field: string; before: string | null; after: string | null };
export type RevisionChanges = {
  fields: FieldChange[]; lines: { section: string; label: string; change: 'added' | 'removed' | 'changed'; fields: FieldChange[] }[];
  lines_truncated: boolean; counts: { added: number; removed: number; changed: number; unchanged: number };
  questions: { resolved: string[]; added: string[]; kept: string[] };
};
export type RevisionEntry = {
  revision: number; sha256: string; created_at: string; author: string | null; actor: string | null;
  request: { id: string; base_revision: number | null; note: string | null; requested_by: string; channel: string; created_at: string;
    answers: (DraftAnswer & { outcome: 'resolved' | 'still_open' })[] } | null;
  changes: RevisionChanges | null;
};
export type TranscriptionMeta = { version: number; source: 'model_image' | 'person'; model: string | null; actor: string; created_at: string };
export type IntakePages = { source_sha256: string; extraction_method: string; pages: string[]; transcription: (TranscriptionMeta & { pages: string[] }) | null };
export type UploadResult = { document_id: string; sha256: string; status: string; duplicate: boolean; media_type: string; filename: string };

// ---- Admin › Device sync ----------------------------------------------------------------------
export type DeviceSyncTier = 'free' | 'full';
export type DeviceSyncSettings = { public_url: string; tier: DeviceSyncTier; updated_at: string; updated_by: string };
export type DeviceConnection = {
  id: number; subject_key: string; label: string; app: string; user_id: string; token_hint: string; token_created_at: string;
  created_by: string; created_at: string; revoked_by: string | null; revoked_at: string | null; last_seen_at: string | null;
  batches?: number; last_batch_at?: string | null; samples?: number; imported?: number; failed?: number;
};
export type DeviceSyncOverview = {
  settings: DeviceSyncSettings | null; tiers: Record<DeviceSyncTier, string[]>; connections: DeviceConnection[];
};
export type DevicePairing = {
  connection: DeviceConnection; token: string; user_id: string; public_url: string; tier: DeviceSyncTier;
  pairing_code: string; qr_svg: string;
};
