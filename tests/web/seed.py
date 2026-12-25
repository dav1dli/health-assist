"""Seed a throwaway database for the web UI smoke test and screenshots (synthetic data only).

Run inside the backend test image (tests/web/run_web_test.sh) with HEALTH_TEST_DB_HOST,
HEALTH_TEST_DB_PORT and HEALTH_TEST_SECRETS_DIR set, like the backend integration tests.

    python tests/web/seed.py ENV_OUT DOCS_DIR

1. creates a database (roles only) and migrates it;
2. creates subject ``alex`` and one principal per role: admin@example.com (admin),
   user@example.com (user, subject ``default``), reader@example.com (reader, subject
   ``alex``, so the reader sees mostly empty states);
3. reuses the backend test fixtures: the clinical seed of test_clinical_db (lab values with
   qualifiers, an unverified unit and an estimate, a transcription, an intake upload with a
   mapped assay result, a deleted upload) and the whole wellbeing seed of test_wellbeing_db;
4. adds ~120 days of invented device data ending yesterday (sleep sessions and stages,
   weight, blood pressure, heart rate, resting heart rate, SpO2, activity rings, hours and a
   workout) so the charts have something to draw, and two manual body-composition entries;
5. runs ``stats refresh``, queues and runs a database check job, queues one more job;
6. writes the database environment (KEY=VALUE lines) to ENV_OUT.

Everything is invented; nothing is read from private/.
"""

from __future__ import annotations

import json
import math
import random
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "backend"))

import psycopg  # noqa: E402
import test_clinical_db as clinical_fixture  # noqa: E402
import test_wellbeing_db as wellbeing_fixture  # noqa: E402
from conftest import cli, create_test_database, make_base_env, make_secrets_dir, superuser  # noqa: E402

from health_assist.wellbeing.common import source_key  # noqa: E402

HUAWEI = "huawei_health_export"
WEIGHT_GAPS = {4, 5, 21, 23, 24, 25, *range(9, 21)}  # days before today without a weighing
LOW_COVERAGE_NIGHTS = {2, 6, 16, 40}  # days before today whose night has a 2-hour stage gap
DISCARDED_NIGHTS = {4, 30}  # days before today whose night has a stage outside its session
RANDOM = random.Random(20240110)


def minimal_pdf(lines: list[str]) -> bytes:
    """A small valid one-page PDF with the given text lines (Helvetica)."""
    text = "BT /F1 14 Tf 72 740 Td 18 TL " + " ".join(f"({line}) Tj T*" for line in lines) + " ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(text)} >>\nstream\n{text}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{offset:010d} 00000 n \n" for offset in offsets).encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def seed_clinical(env, docs: Path) -> None:
    """The clinical test world (test_clinical_db.world) without the tamper cases, plus a few
    more lab metrics so the coverage list has something to search."""
    seed = clinical_fixture.Seed(env, docs)
    pdf = seed.file("default", "originals/lab-a.pdf", minimal_pdf(["Synthetic laboratory report A",
                                                                   "Glucose 5.1 mmol/L (3.9-5.5)",
                                                                   "Invented data for tests"]))
    rec1, rec2 = seed.record("default", pdf, "lab:1"), seed.record("default", pdf, "lab:2")
    seed.observation("default", [rec1], value="5.1", day="2024-01-10")
    seed.observation("default", [rec2], value="5.5", day="2024-03-10")
    seed.observation("default", [rec1], value="90", unit="mg/dL", day="2024-02-10", reference="70-100 mg/dL")
    seed.observation("default", [rec2], value="0.5", text="< 0.5", qualifier="<", day="2024-04-10")
    seed.observation("default", [rec1], value="6.0", unit="mmol/l?", unit_status="unverified", day="2024-05-10")
    seed.observation("default", [rec2], value="7.0", origin="estimated", day="2024-06-10")
    for index, (value, day) in enumerate((("5.3", "2023-06-01"), ("5.6", "2023-09-01"), ("5.2", "2023-12-01"))):
        seed.observation("default", [seed.record("default", pdf, f"lab:g{index}")], value=value, day=day)
    for metric, unit, reference, values in (
            ("lab.synthetic.cholesterol", "mmol/L", "< 5.0 mmol/L", ("4.8", "5.2", "4.6")),
            ("lab.synthetic.haemoglobin", "g/L", "130-170 g/L", ("142", "138", "145")),
            ("lab.synthetic.ferritin", "ug/L", "30-400 ug/L", ("85", "120", "96"))):
        for index, (value, day) in enumerate(zip(values, ("2023-06-01", "2023-12-01", "2024-06-01"))):
            seed.observation("default", [seed.record("default", pdf, f"{metric}:{index}")], metric=metric,
                             value=value, unit=unit, reference=reference, day=day)
    seed.document("default", pdf, "Synthetic PDF text layer")
    transcript = seed.file("default", "transcriptions/lab-a.md",
                           b"# Synthetic lab report A\n\n| Test | Value |\n|---|---|\n| Glucose | 5.1 mmol/L |\n")
    seed.document("default", transcript, "# Synthetic lab report A\n\n| Test | Value |\n|---|---|\n"
                                         "| Glucose | 5.1 mmol/L |\n\n" + "Invented filler text. " * 600 + "TAIL")
    upload = seed.upload("default", minimal_pdf(["Synthetic intake upload", "Glucose 5.4 mmol/L"]),
                         filename="synthetic-upload.pdf")
    result = seed.lab_result("default", upload["upload_id"])
    evidence = seed.lab_result("default", upload["upload_id"], result="5.0", day="2024-02-01")
    seed.mapping("default", result, evidence)
    deleted = seed.upload("default", b"%PDF-1.4 synthetic deleted", accepted=False, filename="deleted.pdf")
    clinical_fixture.sql(env, "INSERT INTO health.document_deletions (document_id, subject_key, filed_document_id, "
                              "source_file_id, source_sha256, deleted_by, reason) VALUES (%s, 'default', %s, %s, %s, "
                              "'local:test', 'synthetic')",
                         (deleted["upload_id"], deleted["document_id"], deleted["file_id"], deleted["sha256"]))
    pending = seed.upload("default", minimal_pdf(["Synthetic pending upload"]), accepted=False,
                          filename="pending-review.pdf",
                          payload={"document_type": "laboratory", "title": "Synthetic pending", "document_date": "2024-08-01"})
    # A page transcription read from the image (the Intake review shows it first).
    clinical_fixture.sql(env, "INSERT INTO intake.transcriptions (document_id, version, subject_key, pages, source, actor) "
                              "VALUES (%s, 1, 'default', '[\"Synthetic pending upload\\nGlucose: 5.4 mmol/L\"]', 'person', "
                              "'local:test')", (pending["upload_id"],))
    # A second revision from the agent answering a revision request with answers: one question
    # resolved, one kept open (the Intake review shows the history and the answered state).
    clinical_fixture.sql(env, "INSERT INTO intake.proposals (document_id, revision, subject_key, sha256, payload) "
                              "VALUES (%s, 2, 'default', %s, %s)",
                         (pending["upload_id"], "e" * 64, json.dumps({
                             "document_type": "laboratory", "title": "Synthetic pending (revised)",
                             "document_date": "2024-08-01", "extraction_model": "synthetic-model",
                             "clarifications": ["Is the unit mmol/L?"]})))
    request_id = "00000000-0000-4000-8000-00000000a002"
    clinical_fixture.sql(env, "INSERT INTO intake.draft_requests (id, document_id, subject_key, base_revision, note, "
                              "requested_by, channel, consent_at, status, claimed_by, claimed_at, attempts, "
                              "result_revision, finished_at) VALUES (%s, %s, 'default', 1, 'synthetic note', "
                              "'local:test', 'web', now(), 'proposed', 'agent:test', now(), 1, 2, now())",
                         (request_id, pending["upload_id"]))
    clinical_fixture.sql(env, "INSERT INTO intake.draft_answers (request_id, position, subject_key, question, answer) "
                              "VALUES (%s, 1, 'default', 'Which laboratory?', 'Synthetic Lab'), "
                              "(%s, 2, 'default', 'Is the unit mmol/L?', 'Yes')", (request_id, request_id))
    # Clinical stats: synthetic metabolic panel values (one in IFCC units, converted for display).
    panel_file = seed.file("default", "originals/panel.pdf", b"%PDF-1.4 synthetic panel")
    for index, (metric, value, unit, day) in enumerate((
            ("lab.hba1c", "5.4", "%", "2022-03-01"), ("lab.hba1c", "40", "mmol/mol", "2023-04-11"),
            ("lab.hba1c", "6.6", "%", "2024-05-20"), ("lab.cholesterol_ldl", "3.4", "mmol/L", "2023-04-11"),
            ("lab.cholesterol_ldl", "128", "mg/dL", "2024-05-20"))):
        seed.observation("default", [seed.record("default", panel_file, f"panel:{index}", day=day)], metric=metric,
                         value=value, unit=unit, day=day, reference="synthetic")
    alex_file = seed.file("alex", "transcriptions/alex.md", b"# Alex synthetic\n")
    seed.observation("alex", [seed.record("alex", alex_file, "lab:1")], value="4.4", day="2024-07-01")
    seed.document("alex", alex_file, "# Alex synthetic report")


class Bulk:
    """Recent device data for ``default`` on one connection (fast)."""

    def __init__(self, conn):
        self.conn = conn
        self.file_id = conn.execute(
            "INSERT INTO health.source_files (subject_key, path, sha256, bytes, kind, evidence_domain, ingest_source) "
            "VALUES ('default', 'huawei/recent.json', %s, 10, 'huawei', 'wellbeing', %s) RETURNING id",
            ("e" * 64, HUAWEI)).fetchone()[0]
        self.count = 0

    def record(self, type_code: str) -> int:
        self.count += 1
        key = f"recent:{self.count}"
        return self.conn.execute(
            "INSERT INTO health.source_records (subject_key, source_file_id, record_key, record_hash, type_code, "
            "time_precision, payload) VALUES ('default', %s, %s, md5(%s) || md5(%s), %s, 'millisecond', '{}') "
            "RETURNING id", (self.file_id, key, key, key + "x", type_code)).fetchone()[0]

    def obs(self, metric, *, value=None, text=None, unit=None, start=None, end=None, device="watch", record=None):
        record = record or self.record(metric)
        self.count += 1
        obs = self.conn.execute(
            """INSERT INTO health.observations (subject_key, semantic_key, metric, value_num, value_text, unit, raw_unit,
                   unit_status, origin, quality_status, timezone_name, start_at, end_at, time_precision, device_code,
                   source_code, evidence_domain, ingest_source)
               VALUES ('default', md5(%s) || md5(%s), %s, %s, %s, %s, %s, 'confirmed', 'device', 'valid', '+0100', %s,
                       %s, 'millisecond', %s, 'app', 'wellbeing', %s) RETURNING id""",
            (f"o{self.count}", f"p{self.count}", metric, value, text, unit, unit, start, end or start, device,
             HUAWEI)).fetchone()[0]
        self.conn.execute("INSERT INTO health.observation_sources (observation_id, record_id, subject_key) "
                          "VALUES (%s, %s, 'default')", (obs, record))
        return obs


def at(day: date, hours: float) -> datetime:
    """UTC instant ``hours`` after local midnight (+01:00) of ``day``."""
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(hours=hours - 1)


def workout_track(start: datetime) -> list:
    """Stored workout heart-rate samples as the legacy importer writes them: ``[epoch ms, bpm]``
    pairs (here every ~30 s over 30 minutes, with one malformed entry the read skips)."""
    start_ms = int(start.timestamp()) * 1000
    pairs: list = [[start_ms + i * 30000 + RANDOM.randint(0, 900), 120 + int(30 * math.sin(i / 8))]
                   for i in range(60)]
    pairs.insert(20, [start_ms + 600000, "n/a"])
    return pairs


def seed_recent(env, days: int = 120) -> None:
    today = date.today()
    first = today - timedelta(days=days)
    watch = wellbeing_fixture.ACT_WATCH
    with superuser(env["HEALTH_DB_NAME"]) as conn:
        bulk = Bulk(conn)
        for offset in range(days):
            day = first + timedelta(days=offset)
            if RANDOM.random() < 0.06 and days - offset > 3:
                continue  # a few nights without a recording
            back = days - offset  # 1 = yesterday
            # Sleep: night ending on ``day``, bedtime around 23:00 the previous evening; a few
            # nights with a stage gap (low_coverage) or a discarded stage (inputs_discarded).
            bed = -1.0 + RANDOM.uniform(-0.6, 0.8)
            wake = 6.6 + RANDOM.uniform(-0.5, 1.0)
            bulk.obs("sleep.session", text="recorded_sleep_session", unit="interval", start=at(day, bed),
                     end=at(day, wake))
            cursor = bed
            cycle = ("SHALLOW", "DEEP", "SHALLOW", "DREAM")
            index = 0
            while cursor < wake - 0.05:
                label = cycle[index % 4]
                if index and index % 7 == 0:
                    label = "WAKE"
                length = {"SHALLOW": 0.6, "DEEP": 0.45, "DREAM": 0.35, "WAKE": 0.12}[label] * RANDOM.uniform(0.7, 1.3)
                stop = min(wake, cursor + length)
                if not (back in LOW_COVERAGE_NIGHTS and bed + 2 <= cursor < bed + 4.2):  # watch off: no stages
                    bulk.obs("sleep.stage", text=f"PROFESSIONAL_SLEEP_{label}", unit="interval",
                             start=at(day, cursor), end=at(day, stop))
                cursor, index = stop, index + 1
            if back in DISCARDED_NIGHTS:  # a stage running past the session end is discarded
                bulk.obs("sleep.stage", text="PROFESSIONAL_SLEEP_WAKE", unit="interval", start=at(day, wake - 0.1),
                         end=at(day, wake + 0.3))
            if offset % 9 == 0:  # an afternoon nap
                bulk.obs("sleep.session", text="recorded_sleep_session", unit="interval", start=at(day, 14),
                         end=at(day, 14.5))
                bulk.obs("sleep.stage", text="PROFESSIONAL_SLEEP_NOON", unit="interval", start=at(day, 14),
                         end=at(day, 14.5))
            # Weight on about half the mornings, slowly trending down, with gaps in the last month:
            # 12 days without a weighing (dashed connection), a 2-day gap (solid across the empty
            # days) and an isolated weighing between two gaps. The last three days are always weighed.
            if back <= 3 or back == 22 or (back not in WEIGHT_GAPS and RANDOM.random() < 0.55):
                kg = 78.0 - offset * 0.02 + RANDOM.uniform(-0.4, 0.4)
                bulk.obs("body_weight", value=f"{kg:.1f}", unit="kg", start=at(day, 7.2), device="scale")
            # Blood pressure every third day (same record pairs systolic/diastolic and pulse).
            if offset % 3 == 0:
                record = bulk.record("bp")
                systolic = 122 + RANDOM.randint(-8, 14)
                diastolic = 79 + RANDOM.randint(-6, 9)
                for metric, value in (("blood_pressure.systolic", systolic), ("blood_pressure.diastolic", diastolic),
                                      ("ecg.mean_heart_rate", 64 + RANDOM.randint(-5, 8))):
                    bulk.obs(metric, value=str(value), unit="mmHg" if metric.startswith("blood") else "bpm",
                             start=at(day, 8), device="cuff", record=record)
                if offset % 6 == 0:  # a second reading in the evening
                    record = bulk.record("bp")
                    for metric, value in (("blood_pressure.systolic", systolic - 4),
                                          ("blood_pressure.diastolic", diastolic - 3)):
                        bulk.obs(metric, value=str(value), unit="mmHg", start=at(day, 20), device="cuff",
                                 record=record)
            # Heart rate: every 30 minutes on the last 10 days, a few samples before.
            hours = range(0, 24 * 2) if offset >= days - 10 else range(16, 40, 8)
            for half in hours:
                hour = half / 2
                bpm = 62 + 18 * max(0.0, math.sin((hour - 7) / 24 * 2 * math.pi)) + RANDOM.uniform(-4, 4)
                bulk.obs("heart_rate.dynamic", value=f"{bpm:.0f}", unit="bpm", start=at(day, hour))
            bulk.obs("heart_rate.resting", value=str(56 + RANDOM.randint(-3, 3)), unit="bpm", start=at(day, 6))
            for hour in (2, 4, 6):
                bulk.obs("oxygen_saturation", value=str(95 + RANDOM.randint(0, 3)), unit="%", start=at(day, hour))
            # Activity rings (primary data, no refresh).
            steps = 6500 + RANDOM.randint(-3000, 5000)
            for metric, value in (("steps", steps), ("move", int(steps * 0.045)),
                                  ("exercise", RANDOM.randint(5, 55))):
                conn.execute("INSERT INTO wellbeing.activity_days (subject_key, source_key, day, metric, unit, "
                             "value_num) VALUES ('default', %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                             (watch, day, metric, {"steps": "count", "move": "kcal", "exercise": "min"}[metric], value))
        # Hours for yesterday and a workout with a heart-rate track.
        yesterday = today - timedelta(days=1)
        record = bulk.record("activity")
        for hour in range(24):
            value = 0 if hour < 7 else RANDOM.randint(50, 900)
            conn.execute(
                "INSERT INTO wellbeing.activity_hours (subject_key, source_key, method_version, day, metric, start_at, "
                "end_at, utc_offset_minutes, unit, value_num, record_id) VALUES ('default', %s, 'activity-hour-v1', "
                "%s, 'steps', %s, %s, 60, 'count', %s, %s)",
                (watch, yesterday, at(yesterday, hour), at(yesterday, hour + 1), value, record))
        workout = "f" * 64
        conn.execute(
            "INSERT INTO wellbeing.activity_workouts (subject_key, source_key, workout_key, day, start_at, end_at, "
            "utc_offset_minutes, activity, duration_ms, calories_kcal, steps, raw_values, record_id) VALUES "
            "('default', %s, %s, %s, %s, %s, 60, 'running', 1800000, 310, 4800, %s, %s)",
            (watch, workout, yesterday, at(yesterday, 18), at(yesterday, 18.5),
             json.dumps({"summaryData": {"maxHeartRate": 165}}), record))
        conn.execute("INSERT INTO wellbeing.activity_workout_evidence (subject_key, source_key, workout_key, record_id) "
                     "VALUES ('default', %s, %s, %s)", (watch, workout, record))
        conn.execute(
            "INSERT INTO wellbeing.workout_heart_rate (subject_key, source_key, workout_key, method_version, record_id, "
            "source_lines, samples, excluded_count) VALUES ('default', %s, %s, 'workout-hr-v1', %s, '[]', %s, 0)",
            (watch, workout, record, json.dumps(workout_track(at(yesterday, 18)))))
        # Manual body composition entries (through the database function, as the web app does).
        for metric, value in (("body_composition.fat_percentage", "21.4"), ("body_composition.waist_circumference", "84.5")):
            status = conn.execute("SELECT status FROM wellbeing.add_body_measurement('default', %s, %s, %s, "
                                  "'local:seed')", (metric, yesterday, value)).fetchone()[0]
            assert status == "saved", status


def main() -> int:
    env_out, docs = Path(sys.argv[1]), Path(sys.argv[2])
    docs.mkdir(parents=True, exist_ok=True)
    env = create_test_database(make_base_env(make_secrets_dir(Path(sys.argv[3]) if len(sys.argv) > 3
                                                             else docs.parent / "seed-secrets")))
    env["HEALTH_DOCUMENTS_DIR"] = str(docs)
    result = cli(env, "db", "migrate")
    assert result.returncode == 0, result.stderr
    sql = clinical_fixture.sql
    sql(env, "SELECT health.create_subject('alex', 'Alex Example', 'Europe/Berlin', 'test')")
    sql(env, "SELECT health.update_subject('default', 'Sam Example', 'Europe/Berlin', 'test')")
    for email, role, subject in (("admin@example.com", "admin", None), ("user@example.com", "user", "default"),
                                 ("reader@example.com", "reader", "alex")):
        sql(env, "SELECT access.create_principal('google', %s, %s, %s, 'test')", (email, role, subject))
    seed_clinical(env, docs)
    wellbeing_fixture.seed(env)
    seed_recent(env)
    for args in (("stats", "refresh"), ("stats", "refresh", "--subject", "alex")):
        refresh = cli(env, *args)
        assert refresh.returncode == 0, refresh.stdout + refresh.stderr
    for args in (("jobs", "request", "database_check", "--reason", "synthetic check"),
                 ("jobs", "run-next"),
                 ("jobs", "request", "validate_clinical", "--subject", "default", "--reason", "synthetic queued")):
        done = cli(env, *args)
        assert done.returncode in (0, 1), done.stdout + done.stderr
    env_out.write_text("".join(f"{key}={value}\n" for key, value in env.items()), encoding="utf-8")
    print(f"seeded {env['HEALTH_DB_NAME']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
