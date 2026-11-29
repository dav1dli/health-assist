"""The ``intake_extract`` job: extract the page text of every received upload.

One job handles all uploads waiting for extraction, oldest first, each in its own
transaction (claim, extract outside any transaction, record). A file that cannot be
extracted fails with a code and the job carries on; the job itself fails only when the
database does. The result holds counts and codes, never content.
"""

from __future__ import annotations

import logging
from collections import Counter
from typing import Callable

import psycopg
from psycopg.types.json import Jsonb

from . import extract

log = logging.getLogger(__name__)
MAX_PER_JOB = 200


def extract_uploads(conn: psycopg.Connection, actor: str,
                    extractor: Callable[[bytes, str], dict] = extract.isolated_extract) -> dict:
    extracted, failures = 0, Counter()
    for _ in range(MAX_PER_JOB):
        with conn.transaction():
            upload = conn.execute("SELECT * FROM intake.claim_extraction(%s)", (actor,)).fetchone()
        if upload is None or upload["id"] is None:
            break
        try:
            result = extractor(bytes(upload["original"]), upload["media_type"])
        except extract.ExtractionFailed as exc:
            with conn.transaction():
                conn.execute("SELECT intake.fail_extraction(%s, %s, %s)", (upload["id"], exc.code, actor))
            failures[exc.code] += 1
            log.info("intake upload %s: extraction failed (%s)", upload["id"], exc.code)
            continue
        with conn.transaction():
            conn.execute("SELECT intake.record_extraction(%s, %s, %s, %s)",
                         (upload["id"], Jsonb(result["pages"]), result["method"], actor))
        extracted += 1
    return {"extracted": extracted, "failed": sum(failures.values()), "failure_codes": dict(failures)}
