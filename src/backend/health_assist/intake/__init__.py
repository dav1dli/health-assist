"""Intake: uploads, page text extraction, draft proposals, review and filing.

| Module | Content |
|---|---|
| ``view`` | Reads: queue, detail, pages, original (``health_web_read``) |
| ``model`` | The proposal model, its canonical hash, defaults and evidence checks |
| ``extract`` | Media type detection and page text extraction (worker, isolated child process) |
| ``store`` | Writes through the ``intake.*`` SQL functions (``health_web_write``) |
| ``worker`` | The ``intake_extract`` job handler (``health_stats_writer``) |

Design: docs/spec/intake.md; rules: docs/reference/clinical.md §9.
"""

from .view import (DOCUMENT_TYPES, QUERY_MAX, QUEUE_OFFSET_MAX, QUEUE_PAGE_DEFAULT, QUEUE_PAGE_MAX,  # noqa: F401
                   IntakeError, IntegrityFailure, UploadDeleted, UploadNotFound, detail, original, pages, queue)
