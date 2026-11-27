"""The agent's read functions, bound to one subject and the ``health_agent`` login.

Each call borrows a pooled ``health_agent`` connection (read-only role and session),
resolves the bound subject (``HEALTH_AGENT_SUBJECT`` or, when unset, the current default
subject) and runs the shared read in clinical.py or wellbeing_evidence.py. The function
names and arguments are those of the legacy ``app.medical_tools`` module that the REST
routes and MCP tools call.
"""

from __future__ import annotations

from .. import clinical, wellbeing_evidence
from ..db import Database

READY_ROLE = "health_agent"


class SubjectUnavailable(Exception):
    """The configured subject does not exist, or there is no default subject."""


class AgentBackend:
    def __init__(self, database: Database, subject: str | None):
        self.database = database
        self.configured_subject = subject

    def _subject(self, conn) -> str:
        if self.configured_subject is not None:
            row = conn.execute("SELECT subject_key FROM health.subjects WHERE subject_key = %s",
                               (self.configured_subject,)).fetchone()
        else:
            row = conn.execute("SELECT subject_key FROM health.subjects WHERE is_default").fetchone()
        if row is None:
            raise SubjectUnavailable("the agent subject is not available")
        return row["subject_key"]

    def _run(self, action):
        with self.database.connection("agent") as conn:
            subject = self._subject(conn)
            conn.rollback()  # the reads start their own snapshot
            return action(conn, subject)

    # ---- readiness ----------------------------------------------------------------------

    def ready(self) -> dict:
        with self.database.connection("agent") as conn:
            conn.execute("SELECT version FROM health.schema_migrations LIMIT 1").fetchone()
            if conn.execute("SELECT current_user AS role").fetchone()["role"] != READY_ROLE:
                raise RuntimeError("unexpected database role")
            self._subject(conn)
        return {"status": "ready"}

    # ---- clinical -----------------------------------------------------------------------

    def coverage(self) -> list[dict]:
        return self._run(clinical.coverage)

    def history(self, metric, start=None, end=None, limit=100, include_unverified=False) -> list[dict]:
        return self._run(lambda conn, s: clinical.history(conn, s, metric, start, end, limit, include_unverified))

    def summary(self, metric, start=None, end=None) -> list[dict]:
        return self._run(lambda conn, s: clinical.summary(conn, s, metric, start, end))

    def assay_history(self, metric=None, start=None, end=None, limit=20) -> list[dict]:
        return self._run(lambda conn, s: clinical.assay_history(conn, s, metric, start, end, limit))

    def documents(self, query="", limit=20) -> list[dict]:
        return self._run(lambda conn, s: clinical.search_documents(conn, s, query, limit))

    def read_document(self, document_id, offset=0, limit=4000) -> list[dict]:
        return self._run(lambda conn, s: clinical.read_document(conn, s, document_id, offset, limit))

    # ---- wellbeing ----------------------------------------------------------------------

    def wellbeing_coverage(self) -> list[dict]:
        return self._run(wellbeing_evidence.coverage)

    def wellbeing_history(self, metric, start=None, end=None, limit=100) -> list[dict]:
        return self._run(lambda conn, s: wellbeing_evidence.history(conn, s, metric, start, end, limit))

    def wellbeing_summary(self, metric, start=None, end=None) -> list[dict]:
        return self._run(lambda conn, s: wellbeing_evidence.summary(conn, s, metric, start, end))
