"""Clinical evidence reads (clinical.md §5, §7): lab results, documents and originals.

Every function takes an open connection and a subject key and only ever reads that
subject's rows. The web app passes ``health_web_read`` connections, the agent API
``health_agent`` connections and the CLI direct ``health_web_read`` connections; the SQL
is the same for all of them (the agent login cannot read ``intake``, so ``original`` and
the document browser are web/CLI only).

Rules shared by every read:

* Values are returned as stored. ``value_num`` and every aggregate are decimal strings
  (exact ``NUMERIC`` text, never a float); units are never converted and values with
  different units are never merged.
* Clinical evidence only (``evidence_domain = 'clinical'``); wellbeing data has its own
  reads (wellbeing_evidence.py).
* History returns preferred rows, by default only ``valid`` quality with a ``confirmed``
  unit (``include_unverified`` adds the rest). Summaries pool only
  ``health.exact_observations`` (exact ``=`` qualifier, numeric, valid, confirmed unit,
  measured origins), so estimates, reporting limits and unverified units never enter a
  mean.
* Documents with a deletion receipt never appear.
* Intake lab results are not observations: they are reachable only through reviewed
  assay mappings (``assay.active_applications``), re-verified against their stored
  fingerprints, and labelled ``source: "intake_assay"`` (observations from reviewed
  documents: ``"reviewed_document"``).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import psycopg

METRIC_PATTERN = r"^[a-z][a-z0-9_.]*$"
METRIC_MAX = 200
HISTORY_LIMIT_DEFAULT = 100
HISTORY_LIMIT_MAX = 100
COVERAGE_LIMIT_MAX = 1000
CITATIONS_MAX = 20
DOCUMENT_OFFSET_MAX = 1_000_000
DOCUMENT_TEXT_LIMIT_MAX = 8000
DOCUMENT_TEXT_LIMIT_DEFAULT = 8000
SEARCH_QUERY_MAX = 2000
SEARCH_LIMIT_MAX = 20
SNIPPET_CHARS = 1000
BROWSE_PAGE_DEFAULT = 50
BROWSE_PAGE_MAX = 100
BROWSE_OFFSET_MAX = 100_000
BROWSE_QUERY_MAX = 200
LINKED_OBSERVATIONS_MAX = 500
FILED_ROWS_MAX = 200
ASSAY_LIMIT_DEFAULT = 20
ASSAY_LIMIT_MAX = 100
ASSAY_SCAN_MAX = 1000
ORIGINAL_MAX_BYTES = 64 << 20
OVERVIEW_LABS = 12
OVERVIEW_DOCUMENTS = 5

SOURCE_REVIEWED = "reviewed_document"
SOURCE_ASSAY = "intake_assay"
SUMMARY_STATISTIC = "sample_mean_not_time_weighted"
ASSAY_INTERPRETATION = "reviewed_transcription_not_numeric_observation_no_visit_merging"

_METRIC = re.compile(METRIC_PATTERN)

# Media types of originals served from the evidence directory, by file suffix. Anything
# else is served as an attachment of type application/octet-stream.
MEDIA_TYPES = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".md": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}


class ClinicalError(Exception):
    code = "clinical_error"


class DocumentNotFound(ClinicalError):
    """No active document with this id for the subject (unknown, other subject, deleted)."""

    code = "document_not_found"


class OriginalUnavailable(ClinicalError):
    """No original bytes can be served for the document."""

    code = "original_unavailable"


class IntegrityFailure(ClinicalError):
    """Stored or evidence-file bytes do not match the recorded SHA-256 or size."""

    code = "integrity_failed"


# ---- Validation helpers ---------------------------------------------------------------------

def check_metric(metric) -> str:
    if not isinstance(metric, str) or len(metric) > METRIC_MAX or not _METRIC.match(metric):
        raise ValueError("invalid metric identifier")
    return metric


def check_limit(limit, maximum: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= maximum:
        raise ValueError(f"limit must be an integer from 1 to {maximum}")
    return limit


def _check_offset(offset, maximum: int) -> int:
    if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= maximum:
        raise ValueError("invalid offset")
    return offset


def date_range(start, end) -> tuple[date | None, date | None]:
    """Inclusive ``YYYY-MM-DD`` bounds (strings or dates); ``start > end`` is an error."""
    def parse(value):
        if value is None or value == "":
            return None
        if isinstance(value, date) and not isinstance(value, datetime):
            return value
        if not isinstance(value, str) or len(value) != 10:
            raise ValueError("dates must be YYYY-MM-DD")
        return date.fromisoformat(value)
    parsed_start, parsed_end = parse(start), parse(end)
    if parsed_start and parsed_end and parsed_start > parsed_end:
        raise ValueError("start date must not follow end date")
    return parsed_start, parsed_end


def _exact(value):
    """NUMERIC as its exact text; everything else unchanged."""
    return str(value) if isinstance(value, Decimal) else value


def _plain(row: dict) -> dict:
    return {key: _exact(value) for key, value in row.items()}


def _begin_read(conn: psycopg.Connection) -> None:
    """One snapshot for all statements of a read (must be the first statement)."""
    if not conn.autocommit and conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    conn.execute("SET LOCAL statement_timeout = '10s'")


# Documents with a deletion receipt are hidden everywhere.
_NOT_DELETED = ("NOT EXISTS (SELECT 1 FROM health.document_deletions deleted "
                "WHERE deleted.source_file_id = sf.id OR deleted.filed_document_id = d.id)")


# ---- Lab results ----------------------------------------------------------------------------

def coverage(conn: psycopg.Connection, subject_key: str) -> list[dict]:
    """Clinical observations grouped by metric, unit, unit status, origin and qualifier,
    with ``count`` and ``first_date``/``last_date``."""
    _begin_read(conn)
    return conn.execute(
        """SELECT metric, unit, unit_status, origin, qualifier, count(*) AS count,
                  min(collection_date) AS first_date, max(collection_date) AS last_date
             FROM health.observations
            WHERE subject_key = %s AND evidence_domain = 'clinical'
            GROUP BY metric, unit, unit_status, origin, qualifier
            ORDER BY metric, unit NULLS FIRST, unit_status, origin, qualifier""", (subject_key,)).fetchall()


def _citations(conn, observation_ids: list[int], subject_key: str) -> dict[int, list[dict]]:
    """Up to CITATIONS_MAX citations per observation: ``{path, sha256, record_key, type_code}``."""
    if not observation_ids:
        return {}
    rows = conn.execute(
        """SELECT observation_id, path, sha256, record_key, type_code FROM (
               SELECT os.observation_id, sf.path, sf.sha256, sr.record_key, sr.type_code,
                      row_number() OVER (PARTITION BY os.observation_id ORDER BY sf.path, sr.record_key) AS n
                 FROM health.observation_sources os
                 JOIN health.source_records sr ON sr.id = os.record_id AND sr.subject_key = os.subject_key
                 JOIN health.source_files sf ON sf.id = sr.source_file_id AND sf.subject_key = sr.subject_key
                WHERE os.observation_id = ANY(%s) AND os.subject_key = %s) cited
            WHERE n <= %s ORDER BY observation_id, path, record_key""",
        (observation_ids, subject_key, CITATIONS_MAX)).fetchall()
    found: dict[int, list[dict]] = {}
    for row in rows:
        found.setdefault(row.pop("observation_id"), []).append(row)
    return found


def history(conn: psycopg.Connection, subject_key: str, metric: str, start=None, end=None,
            limit: int = HISTORY_LIMIT_DEFAULT, include_unverified: bool = False) -> list[dict]:
    """Full observation rows of one clinical metric, newest first, each with ``citations``.

    Preferred rows only; unless ``include_unverified``, only ``valid`` quality with a
    ``confirmed`` unit. Dates filter ``collection_date`` inclusively.
    """
    check_metric(metric)
    check_limit(limit, HISTORY_LIMIT_MAX)
    start, end = date_range(start, end)
    if not isinstance(include_unverified, bool):
        raise ValueError("include_unverified must be a boolean")
    _begin_read(conn)
    rows = conn.execute(
        """SELECT * FROM health.observations
            WHERE subject_key = %(subject)s AND evidence_domain = 'clinical' AND metric = %(metric)s
              AND is_preferred
              AND (%(all)s OR (quality_status = 'valid' AND unit_status = 'confirmed'))
              AND (%(start)s::date IS NULL OR collection_date >= %(start)s::date)
              AND (%(end)s::date IS NULL OR collection_date <= %(end)s::date)
            ORDER BY collection_date DESC NULLS LAST, collection_local DESC NULLS LAST, id DESC
            LIMIT %(limit)s""",
        {"subject": subject_key, "metric": metric, "all": include_unverified, "start": start, "end": end,
         "limit": limit}).fetchall()
    citations = _citations(conn, [row["id"] for row in rows], subject_key)
    return [{**_plain(row), "citations": citations.get(row["id"], [])} for row in rows]


def summary(conn: psycopg.Connection, subject_key: str, metric: str, start=None, end=None) -> list[dict]:
    """Per unit, from ``health.exact_observations`` only: ``unit, count, minimum, maximum,
    sample_mean`` (decimal strings), up to 20 citations, ``citations_truncated`` and
    ``statistic: sample_mean_not_time_weighted``. Units are never merged."""
    check_metric(metric)
    start, end = date_range(start, end)
    _begin_read(conn)
    params = {"subject": subject_key, "metric": metric, "start": start, "end": end}
    where = ("o.subject_key = %(subject)s AND o.metric = %(metric)s "
             "AND (%(start)s::date IS NULL OR o.collection_date >= %(start)s::date) "
             "AND (%(end)s::date IS NULL OR o.collection_date <= %(end)s::date)")
    rows = conn.execute(
        f"""SELECT o.unit, count(*) AS count, min(o.value_num) AS minimum, max(o.value_num) AS maximum,
                   avg(o.value_num) AS sample_mean
              FROM health.exact_observations o WHERE {where}
             GROUP BY o.unit ORDER BY o.unit NULLS FIRST""", params).fetchall()
    result = []
    for row in rows:
        citations = conn.execute(
            f"""SELECT DISTINCT sf.path, sf.sha256, sr.record_key, sr.type_code
                  FROM health.exact_observations o
                  JOIN health.observation_sources os ON os.observation_id = o.id AND os.subject_key = o.subject_key
                  JOIN health.source_records sr ON sr.id = os.record_id AND sr.subject_key = os.subject_key
                  JOIN health.source_files sf ON sf.id = sr.source_file_id AND sf.subject_key = sr.subject_key
                 WHERE {where} AND o.unit IS NOT DISTINCT FROM %(unit)s
                 ORDER BY sf.path, sr.record_key, sr.type_code, sf.sha256 LIMIT %(cap)s""",
            {**params, "unit": row["unit"], "cap": CITATIONS_MAX + 1}).fetchall()
        result.append({**_plain(row), "citations": citations[:CITATIONS_MAX],
                       "citations_truncated": len(citations) > CITATIONS_MAX, "statistic": SUMMARY_STATISTIC})
    return result


def summary_exclusions(conn: psycopg.Connection, subject_key: str, metric: str, start=None, end=None) -> int:
    """How many clinical observations of the metric in the range are not eligible for the
    summary (qualifier other than '=', unverified unit or quality, estimate, text only)."""
    check_metric(metric)
    start, end = date_range(start, end)
    row = conn.execute(
        """SELECT count(*) AS excluded FROM health.observations o
            WHERE o.subject_key = %(subject)s AND o.evidence_domain = 'clinical' AND o.metric = %(metric)s
              AND (%(start)s::date IS NULL OR o.collection_date >= %(start)s::date)
              AND (%(end)s::date IS NULL OR o.collection_date <= %(end)s::date)
              AND NOT EXISTS (SELECT 1 FROM health.exact_observations e WHERE e.id = o.id)""",
        {"subject": subject_key, "metric": metric, "start": start, "end": end}).fetchone()
    return int(row["excluded"])


# ---- Reviewed assay mappings (read side of clinical.md §5) --------------------------------

def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _json_default(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    raise TypeError("unsupported value")


_SNAPSHOT_FIELDS = ("id", "test_name", "collection_date", "result_text", "unit", "reference_text", "specimen",
                    "method", "laboratory", "accession", "evidence", "source_sha256", "source_path",
                    "intake_proposal_sha256")
_CONTEXT_FIELDS = ("alias", "unit", "specimen", "method", "laboratory", "reference_text")


def result_snapshot(row: dict) -> dict:
    """The fingerprinted view of an intake lab result (same fields and encoding as the
    legacy assay tooling, so stored fingerprints verify)."""
    snapshot = {field: row.get(field) for field in _SNAPSHOT_FIELDS}
    snapshot["document_id"] = str(row["document_id"])
    return json.loads(json.dumps(snapshot, default=_json_default))


def result_fingerprint(row: dict) -> str:
    return hashlib.sha256(_canonical(result_snapshot(row)).encode()).hexdigest()


def _context_matches(context, row: dict) -> bool:
    """Exact equality of the mapping context with the result (null is not a wildcard)."""
    if not isinstance(context, dict) or not set(context) <= set(_CONTEXT_FIELDS):
        return False
    expected = {"alias": row["test_name"], **{field: row.get(field) for field in _CONTEXT_FIELDS[1:]}}
    return {field: context.get(field) for field in _CONTEXT_FIELDS} == expected


def _intake_results(conn, subject_key: str, ids: list[int]) -> dict[int, dict]:
    """Accepted clinical intake lab results by id, with their source binding (not deleted)."""
    if not ids:
        return {}
    rows = conn.execute(
        """SELECT result.*, source.sha256 AS source_sha256, source.path AS source_path,
                  accepted.proposal_sha256 AS intake_proposal_sha256
             FROM health.intake_laboratory_results result
             JOIN health.accepted_intakes accepted
               ON accepted.document_id = result.document_id AND accepted.subject_key = result.subject_key
             JOIN health.source_files source
               ON source.id = accepted.source_file_id AND source.subject_key = accepted.subject_key
            WHERE result.id = ANY(%s) AND result.subject_key = %s AND source.evidence_domain = 'clinical'
              AND NOT EXISTS (SELECT 1 FROM health.document_deletions deleted
                               WHERE deleted.document_id = result.document_id)""", (ids, subject_key)).fetchall()
    return {row["id"]: row for row in rows}


def assay_metrics(conn: psycopg.Connection, subject_key: str, limit: int = ASSAY_LIMIT_DEFAULT) -> list[dict]:
    """Canonical metrics with an active mapping application for the subject:
    ``[{canonical_metric}]`` (the legacy discovery shape)."""
    check_limit(limit, ASSAY_LIMIT_MAX)
    _begin_read(conn)
    return conn.execute(
        "SELECT DISTINCT canonical_metric FROM assay.active_applications WHERE subject_key = %s "
        "ORDER BY canonical_metric LIMIT %s", (subject_key, limit)).fetchall()


def assay_history(conn: psycopg.Connection, subject_key: str, metric: str | None = None, start=None, end=None,
                  limit: int = ASSAY_LIMIT_DEFAULT) -> list[dict]:
    """Without ``metric``: the active canonical metrics (dates not allowed). With it: the
    mapped intake results, newest first, re-verified against the stored result and evidence
    fingerprints and the mapping context; drifted bindings are dropped silently."""
    check_limit(limit, ASSAY_LIMIT_MAX)
    start, end = date_range(start, end)
    if metric is None:
        if start or end:
            raise ValueError("discover metrics before filtering dates")
        return assay_metrics(conn, subject_key, limit)
    check_metric(metric)
    _begin_read(conn)
    applications = conn.execute(
        """SELECT application.* FROM assay.active_applications application
             JOIN health.intake_laboratory_results result ON result.id = application.result_id
            WHERE application.subject_key = %(subject)s AND application.canonical_metric = %(metric)s
              AND (%(start)s::date IS NULL OR result.collection_date >= %(start)s::date)
              AND (%(end)s::date IS NULL OR result.collection_date <= %(end)s::date)
            ORDER BY result.collection_date DESC NULLS LAST, result.id DESC LIMIT %(limit)s""",
        {"subject": subject_key, "metric": metric, "start": start, "end": end, "limit": limit}).fetchall()
    ids = sorted({i for row in applications for i in (row["result_id"], row["mapping_evidence_result_id"])})
    sources = _intake_results(conn, subject_key, ids)
    results = []
    for application in applications:
        result = sources.get(application["result_id"])
        evidence = sources.get(application["mapping_evidence_result_id"])
        if (result is None or evidence is None or result_fingerprint(result) != application["result_sha256"]
                or result_fingerprint(evidence) != application["mapping_evidence_sha256"]
                or not _context_matches(application["context"], result)):
            continue
        results.append({**result_snapshot(result), "canonical_metric": metric,
                        "mapping_id": str(application["mapping_id"]), "mapping_version": application["version"],
                        "mapping_proposal_sha256": application["proposal_sha256"],
                        "application_id": str(application["id"]),
                        "interpretation": ASSAY_INTERPRETATION})
    return results


def assay_coverage(conn: psycopg.Connection, subject_key: str) -> list[dict]:
    """Verified mapped intake results per canonical metric and unit:
    ``{metric, unit, count, first_date, last_date, source: "intake_assay"}``."""
    items: dict[tuple, dict] = {}
    for row in assay_metrics(conn, subject_key, ASSAY_LIMIT_MAX):
        for result in assay_history(conn, subject_key, row["canonical_metric"], limit=ASSAY_LIMIT_MAX):
            key = (result["canonical_metric"], result["unit"])
            item = items.setdefault(key, {"metric": key[0], "unit": key[1], "count": 0, "first_date": None,
                                          "last_date": None, "source": SOURCE_ASSAY})
            item["count"] += 1
            day = result["collection_date"]
            if day:
                item["first_date"] = min(filter(None, (item["first_date"], day)))
                item["last_date"] = max(filter(None, (item["last_date"], day)))
    return [items[key] for key in sorted(items, key=lambda k: (k[0], k[1] or ""))]


# ---- Documents: agent search and excerpts (clinical.md §7.1) --------------------------------

def search_documents(conn: psycopg.Connection, subject_key: str, query: str = "", limit: int = SEARCH_LIMIT_MAX
                     ) -> list[dict]:
    """Case-insensitive substring search over content and path: ``document_id, path, sha256,
    kind, trust_note, snippet`` (the first 1000 characters), ordered by path."""
    check_limit(limit, 1000)
    if not isinstance(query, str) or len(query) > SEARCH_QUERY_MAX:
        raise ValueError("document query must be text of at most 2000 characters")
    _begin_read(conn)
    return conn.execute(
        f"""SELECT d.id AS document_id, sf.path, sf.sha256, d.kind, d.trust_note,
                   left(d.content, {SNIPPET_CHARS}) AS snippet
              FROM health.documents d
              JOIN health.source_files sf ON sf.id = d.source_file_id AND sf.subject_key = d.subject_key
             WHERE d.subject_key = %(subject)s AND {_NOT_DELETED}
               AND (position(lower(%(query)s) IN lower(d.content)) > 0
                    OR position(lower(%(query)s) IN lower(sf.path)) > 0)
             ORDER BY sf.path, d.id LIMIT %(limit)s""",
        {"subject": subject_key, "query": query, "limit": limit}).fetchall()


def _page(row: dict, offset: int) -> dict:
    following = offset + len(row["text"])
    row["offset"] = offset
    row["next_offset"] = following if following < row["total_chars"] else None
    row["truncated"] = row["next_offset"] is not None
    return row


def read_document(conn: psycopg.Connection, subject_key: str, document_id: int, offset: int = 0,
                  limit: int = 4000) -> list[dict]:
    """A character slice of a document: a list with one row ``{document_id, path, sha256,
    kind, trust_note, total_chars, text, offset, next_offset, truncated}``, or empty."""
    if isinstance(document_id, bool) or not isinstance(document_id, int) or document_id < 1:
        raise ValueError("invalid document identifier")
    _check_offset(offset, DOCUMENT_OFFSET_MAX)
    check_limit(limit, DOCUMENT_TEXT_LIMIT_MAX)
    _begin_read(conn)
    rows = conn.execute(
        f"""SELECT d.id AS document_id, sf.path, sf.sha256, d.kind, d.trust_note,
                   char_length(d.content) AS total_chars, substring(d.content FROM %(from)s FOR %(for)s) AS text
              FROM health.documents d
              JOIN health.source_files sf ON sf.id = d.source_file_id AND sf.subject_key = d.subject_key
             WHERE d.id = %(id)s AND d.subject_key = %(subject)s AND {_NOT_DELETED}""",
        {"from": offset + 1, "for": limit, "id": document_id, "subject": subject_key}).fetchall()
    return [_page(row, offset) for row in rows]


# ---- Documents: browser (web and CLI) -------------------------------------------------------

_SAFE_DATE = ("CASE WHEN {v} ~ '^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}$' AND pg_input_is_valid({v}, 'date') "
              "THEN ({v})::date END")

# One row per active document: file, upload (if filed from intake), display date.
_DOCUMENTS_CTE = f"""
WITH filed AS (
    SELECT d.id AS document_id, d.subject_key, sf.id AS source_file_id, sf.path, sf.sha256 AS source_sha256,
           sf.bytes AS source_bytes, d.kind, d.trust_note, d.updated_at, sf.imported_at,
           upload.id AS upload_id, upload.media_type AS upload_media_type,
           COALESCE(upload.filename, regexp_replace(sf.path, '^.*/', '')) AS filename,
           COALESCE((SELECT max(sr.collection_date) FROM health.source_records sr WHERE sr.source_file_id = sf.id),
                    {_SAFE_DATE.format(v="accepted.payload->>'document_date'")},
                    sf.imported_at::date) AS display_date,
           (SELECT count(*) FROM health.source_records sr WHERE sr.source_file_id = sf.id) AS record_count,
           (SELECT count(DISTINCT os.observation_id) FROM health.source_records sr
              JOIN health.observation_sources os ON os.record_id = sr.id
             WHERE sr.source_file_id = sf.id) AS observation_count,
           d.content
      FROM health.documents d
      JOIN health.source_files sf ON sf.id = d.source_file_id AND sf.subject_key = d.subject_key
      LEFT JOIN intake.documents upload ON upload.sha256 = sf.sha256 AND upload.subject_key = d.subject_key
      LEFT JOIN health.accepted_intakes accepted
        ON accepted.source_file_id = sf.id AND accepted.subject_key = d.subject_key
     WHERE d.subject_key = %(subject)s AND {_NOT_DELETED}
)
"""

_LIST_COLUMNS = ("document_id, path, filename, source_sha256, kind, updated_at, imported_at, display_date, "
                 "record_count, observation_count, "
                 "CASE WHEN upload_id IS NOT NULL THEN 'intake_upload' ELSE 'bundle_import' END AS origin")


def list_documents(conn: psycopg.Connection, subject_key: str, query: str = "", kind: str | None = None,
                   start=None, end=None, limit: int = BROWSE_PAGE_DEFAULT, offset: int = 0) -> dict:
    """``{items, limit, offset, next_offset}``: active documents, newest display date first.
    ``query`` matches filename, path and text (case-insensitive substring)."""
    check_limit(limit, BROWSE_PAGE_MAX)
    _check_offset(offset, BROWSE_OFFSET_MAX)
    if not isinstance(query, str) or len(query) > BROWSE_QUERY_MAX:
        raise ValueError("query must be at most 200 characters")
    if kind is not None and (not isinstance(kind, str) or not 1 <= len(kind) <= 100):
        raise ValueError("invalid document kind")
    start, end = date_range(start, end)
    _begin_read(conn)
    rows = conn.execute(
        _DOCUMENTS_CTE + f"""
        SELECT {_LIST_COLUMNS} FROM filed
         WHERE (%(start)s::date IS NULL OR display_date >= %(start)s::date)
           AND (%(end)s::date IS NULL OR display_date <= %(end)s::date)
           AND (%(kind)s::text IS NULL OR kind = %(kind)s::text)
           AND (%(query)s = '' OR position(lower(%(query)s) IN lower(filename || ' ' || path || ' ' || content)) > 0)
         ORDER BY display_date DESC, imported_at DESC, document_id
         LIMIT %(limit)s OFFSET %(offset)s""",
        {"subject": subject_key, "start": start, "end": end, "kind": kind, "query": query.strip(),
         "limit": limit + 1, "offset": offset}).fetchall()
    return {"items": rows[:limit], "limit": limit, "offset": offset,
            "next_offset": offset + limit if len(rows) > limit else None}


def check_relative_path(path) -> str:
    """A stored relative path that is safe to resolve under a directory: no absolute
    path, drive, backslash, empty/``.``/``..`` segment or control character."""
    if not isinstance(path, str) or not path or len(path) > 1024:
        raise OriginalUnavailable("invalid path")
    if path.startswith("/") or "\\" in path or ":" in path.split("/")[0]:
        raise OriginalUnavailable("unsafe path")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        raise OriginalUnavailable("unsafe path")
    if any(part in ("", ".", "..") for part in path.split("/")):
        raise OriginalUnavailable("unsafe path")
    return path


def _open_evidence_file(root: Path, relative: str) -> int:
    """Open ``root/relative`` read-only without following any symlink on the way."""
    check_relative_path(relative)
    parts = relative.split("/")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    directory_flags = flags | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(root, directory_flags)
    except OSError:
        raise OriginalUnavailable("evidence directory unavailable") from None
    try:
        for part in parts[:-1]:
            next_fd = os.open(part, directory_flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        file_fd = os.open(parts[-1], flags, dir_fd=fd)
    except OSError:  # missing, a symlink (ELOOP) or not a directory
        raise OriginalUnavailable("evidence file unavailable") from None
    finally:
        os.close(fd)
    return file_fd


def evidence_file_status(documents_dir: Path | None, relative: str, expected_bytes: int) -> bool:
    """True when the evidence file exists as a regular file of the recorded size (no hash
    check; used to say whether an original is offered)."""
    if documents_dir is None:
        return False
    try:
        fd = _open_evidence_file(documents_dir, relative)
    except OriginalUnavailable:
        return False
    try:
        info = os.fstat(fd)
        return stat.S_ISREG(info.st_mode) and info.st_size == expected_bytes
    finally:
        os.close(fd)


def read_evidence_file(documents_dir: Path, relative: str, expected_sha256: str, expected_bytes: int) -> bytes:
    """The bytes of an evidence file after the size and SHA-256 checks.
    OriginalUnavailable: missing, unsafe path, symlink or not a regular file.
    IntegrityFailure: size or hash differ from ``health.source_files``."""
    fd = _open_evidence_file(documents_dir, relative)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OriginalUnavailable("not a regular file")
        if info.st_size != expected_bytes or info.st_size > ORIGINAL_MAX_BYTES:
            raise IntegrityFailure("evidence file size differs from the record")
        with os.fdopen(os.dup(fd), "rb") as handle:
            data = handle.read(ORIGINAL_MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) != expected_bytes or hashlib.sha256(data).hexdigest() != expected_sha256:
        raise IntegrityFailure("evidence file hash differs from the record")
    return data


def _document_row(conn, subject_key: str, document_id: int, offset: int, limit: int) -> dict:
    row = conn.execute(
        _DOCUMENTS_CTE + """
        SELECT document_id, subject_key AS subject, path, filename, source_sha256, source_bytes, source_file_id, kind,
               trust_note, updated_at, imported_at, display_date, record_count, observation_count,
               upload_id, upload_media_type,
               char_length(content) AS total_chars, substring(content FROM %(from)s FOR %(for)s) AS text
          FROM filed WHERE document_id = %(id)s""",
        {"subject": subject_key, "id": document_id, "from": offset + 1, "for": limit}).fetchone()
    if row is None:
        raise DocumentNotFound("no such document")
    return row


def document_detail(conn: psycopg.Connection, subject_key: str, document_id: int, offset: int = 0,
                    limit: int = DOCUMENT_TEXT_LIMIT_DEFAULT, documents_dir: Path | None = None) -> dict:
    """Metadata, one page of text, linked observations (with qualifier, unit, quality and
    reference text), and for documents filed from an intake upload the accepted proposal
    with its filed rows. ``original`` says where the original would come from
    (``intake_upload``, ``evidence_file``) or null when none is available."""
    if isinstance(document_id, bool) or not isinstance(document_id, int) or document_id < 1:
        raise ValueError("invalid document identifier")
    _check_offset(offset, DOCUMENT_OFFSET_MAX)
    check_limit(limit, DOCUMENT_TEXT_LIMIT_MAX)
    _begin_read(conn)
    row = _document_row(conn, subject_key, document_id, offset, limit)
    source_file_id, upload_id = row.pop("source_file_id"), row.pop("upload_id")
    media_type, source_bytes = row.pop("upload_media_type"), row.pop("source_bytes")
    observations = conn.execute(
        """SELECT o.id, o.metric, o.value_num, o.value_text, o.qualifier, o.unit, o.unit_status, o.origin,
                  o.quality_status, o.reference_text, o.collection_date, o.time_precision,
                  sr.record_key, sr.type_code
             FROM health.source_records sr
             JOIN health.observation_sources os ON os.record_id = sr.id AND os.subject_key = sr.subject_key
             JOIN health.observations o ON o.id = os.observation_id AND o.subject_key = os.subject_key
            WHERE sr.source_file_id = %s AND sr.subject_key = %s AND o.evidence_domain = 'clinical'
            ORDER BY o.collection_date DESC NULLS LAST, o.metric, sr.record_key, o.id
            LIMIT %s""", (source_file_id, subject_key, LINKED_OBSERVATIONS_MAX + 1)).fetchall()
    accepted = conn.execute(
        "SELECT document_id, revision, proposal_sha256, payload FROM health.accepted_intakes "
        "WHERE source_file_id = %s AND subject_key = %s", (source_file_id, subject_key)).fetchone()
    if accepted is not None:
        upload = accepted["document_id"]
        accepted = {
            "upload_id": str(upload), "revision": accepted["revision"],
            "proposal_sha256": accepted["proposal_sha256"], "payload": accepted["payload"],
            "laboratory_results": [_plain(r) for r in conn.execute(
                "SELECT id, test_name, collection_date, result_text, unit, reference_text, specimen, method, "
                "laboratory, accession FROM health.intake_laboratory_results WHERE document_id = %s "
                "AND subject_key = %s ORDER BY id LIMIT %s", (upload, subject_key, FILED_ROWS_MAX)).fetchall()],
            "medication_orders": [_plain(r) for r in conn.execute(
                "SELECT id, drug_name, strength, formulation, dose, route, schedule_text, start_date, end_date, "
                "indication_text, indication_source FROM health.medication_orders WHERE document_id = %s "
                "AND subject_key = %s ORDER BY id LIMIT %s", (upload, subject_key, FILED_ROWS_MAX)).fetchall()],
        }
    if upload_id is not None:
        original = {"source": "intake_upload", "media_type": media_type}
    elif evidence_file_status(documents_dir, row["path"], source_bytes):
        original = {"source": "evidence_file", "media_type": media_type_for(row["path"])}
    else:
        original = None
    return {**_page(row, offset), "original": original,
            "observations": [_plain(o) for o in observations[:LINKED_OBSERVATIONS_MAX]],
            "observations_truncated": len(observations) > LINKED_OBSERVATIONS_MAX,
            "accepted_proposal": accepted}


def media_type_for(path: str) -> str | None:
    """The media type served for an evidence file, or None (served as a download)."""
    return MEDIA_TYPES.get(Path(path).suffix.lower())


def original(conn: psycopg.Connection, subject_key: str, document_id: int, documents_dir: Path | None = None
             ) -> dict:
    """``{filename, media_type, data, source_sha256, source}`` for the original of a document.

    * Filed from an intake upload: the stored upload bytes, verified against their SHA-256
      (mismatch: IntegrityFailure).
    * Otherwise (bundle-imported): the evidence file ``documents_dir/<source_files.path>``,
      opened without following symlinks; missing or unsafe: OriginalUnavailable; size or
      SHA-256 differing from ``health.source_files``: IntegrityFailure.
    """
    if isinstance(document_id, bool) or not isinstance(document_id, int) or document_id < 1:
        raise ValueError("invalid document identifier")
    _begin_read(conn)
    row = conn.execute(
        f"""SELECT sf.path, sf.sha256, sf.bytes, upload.filename, upload.media_type, upload.original,
                   upload.sha256 AS upload_sha256
              FROM health.documents d
              JOIN health.source_files sf ON sf.id = d.source_file_id AND sf.subject_key = d.subject_key
              LEFT JOIN intake.documents upload ON upload.sha256 = sf.sha256 AND upload.subject_key = d.subject_key
             WHERE d.id = %s AND d.subject_key = %s AND {_NOT_DELETED}""", (document_id, subject_key)).fetchone()
    if row is None:
        raise DocumentNotFound("no such document")
    if row["original"] is not None:
        data = bytes(row["original"])
        if hashlib.sha256(data).hexdigest() != row["sha256"]:
            raise IntegrityFailure("stored original failed its integrity check")
        return {"filename": row["filename"], "media_type": row["media_type"], "data": data,
                "source_sha256": row["sha256"], "source": "intake_upload"}
    if documents_dir is None:
        raise OriginalUnavailable("no evidence directory configured")
    data = read_evidence_file(documents_dir, row["path"], row["sha256"], row["bytes"])
    return {"filename": row["path"].rsplit("/", 1)[-1], "media_type": media_type_for(row["path"]), "data": data,
            "source_sha256": row["sha256"], "source": "evidence_file"}


# ---- Overview -------------------------------------------------------------------------------

def overview(conn: psycopg.Connection, subject_key: str) -> dict:
    """``{latest_labs, recent_documents}``. ``latest_labs``: per metric and unit the newest
    preferred, valid, confirmed-unit clinical value (any qualifier, shown as recorded),
    newest first (``source: "reviewed_document"``). ``recent_documents``: the newest active
    documents (``source``: ``bundle_import`` or ``intake_upload``). Every item carries
    ``domain``, ``source`` and ``date``."""
    _begin_read(conn)
    labs = conn.execute(
        """SELECT * FROM (
               SELECT DISTINCT ON (metric, unit) id, metric, value_num, value_text, qualifier, unit, origin,
                      reference_text, collection_date AS date, time_precision
                 FROM health.observations
                WHERE subject_key = %s AND evidence_domain = 'clinical' AND is_preferred
                  AND quality_status = 'valid' AND unit_status = 'confirmed' AND collection_date IS NOT NULL
                ORDER BY metric, unit, collection_date DESC, collection_local DESC NULLS LAST, id DESC) latest
            ORDER BY date DESC, metric, unit NULLS FIRST LIMIT %s""", (subject_key, OVERVIEW_LABS)).fetchall()
    documents = conn.execute(
        _DOCUMENTS_CTE + """
        SELECT document_id, filename, kind, display_date AS date, imported_at,
               CASE WHEN upload_id IS NOT NULL THEN 'intake_upload' ELSE 'bundle_import' END AS source
          FROM filed ORDER BY display_date DESC, imported_at DESC, document_id LIMIT %(limit)s""",
        {"subject": subject_key, "limit": OVERVIEW_DOCUMENTS}).fetchall()
    return {
        "latest_labs": [{**_plain(row), "domain": "clinical", "source": SOURCE_REVIEWED} for row in labs],
        "recent_documents": [{**row, "domain": "clinical"} for row in documents],
    }
