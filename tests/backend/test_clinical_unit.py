"""Clinical slice without a database: pure helpers, route requirements, the agent API
boundary and MCP surface (with a fake backend), CLI tables. Synthetic data only."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import date, datetime, timezone
from decimal import Decimal

import psycopg
import pytest
from conftest import FakePrincipals, google_headers, local_headers
from fastapi.testclient import TestClient

from health_assist import clinical
from health_assist.agent_api import create_app as create_agent_app
from health_assist.agent_api.app import POST_PATHS, read_agent_token
from health_assist.agent_api.mcp_server import MCP_ARGUMENTS, TOOL_NAMES, unknown_arguments
from health_assist.agent_api.serialize import envelope_or_error
from health_assist.agent_api.smoke import shape
from health_assist.cli import build_parser
from health_assist.config import ConfigError, Settings
from health_assist.web import create_app
from health_assist.web.principals import Principal

# The tool list of the Hermes registration (legacy hermes/register_medical_mcp.py TOOLS) and
# the REST paths of the legacy medical API (app/api.py): both must stay exactly these.
HERMES_TOOLS = [
    "medical_coverage", "medical_history", "medical_summary",
    "wellbeing_coverage", "wellbeing_history", "wellbeing_summary",
    "medical_search_documents", "medical_read_document",
    "medical_assay_history",
]
LEGACY_REST_PATHS = {"/v1/ready", "/v1/coverage", "/v1/history", "/v1/summary", "/v1/wellbeing/coverage",
                     "/v1/wellbeing/history", "/v1/wellbeing/summary", "/v1/documents", "/v1/document",
                     "/v1/assays/history"}
TOKEN = "T" * 43


# ---- Pure helpers ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["../outside.md", "/etc/passwd", "a//b.md", "a/./b.md", "a/../b.md", "C:/x.md",
                                  "a\\b.md", "a/\x00.md", "", "x" * 1025, "a/"])
def test_unsafe_relative_paths_are_refused(path):
    with pytest.raises(clinical.OriginalUnavailable):
        clinical.check_relative_path(path)


def test_safe_relative_path():
    assert clinical.check_relative_path("transcriptions/report-2024.md") == "transcriptions/report-2024.md"


def _write(path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def test_evidence_file_checks(tmp_path):
    root = tmp_path / "docs"
    good = _write(root / "transcriptions" / "a.md", b"# synthetic\n")
    assert clinical.read_evidence_file(root, "transcriptions/a.md", good, 12) == b"# synthetic\n"
    with pytest.raises(clinical.IntegrityFailure):  # hash differs
        clinical.read_evidence_file(root, "transcriptions/a.md", "0" * 64, 12)
    with pytest.raises(clinical.IntegrityFailure):  # size differs
        clinical.read_evidence_file(root, "transcriptions/a.md", good, 13)
    with pytest.raises(clinical.OriginalUnavailable):  # missing
        clinical.read_evidence_file(root, "transcriptions/b.md", good, 12)
    secret = _write(tmp_path / "secret.md", b"# synthetic\n")
    os.symlink(tmp_path / "secret.md", root / "transcriptions" / "link.md")
    os.symlink(tmp_path, root / "up")
    for relative in ("transcriptions/link.md", "up/secret.md", "../secret.md"):
        with pytest.raises(clinical.OriginalUnavailable):
            clinical.read_evidence_file(root, relative, secret, 12)
    assert clinical.evidence_file_status(root, "transcriptions/a.md", 12) is True
    assert clinical.evidence_file_status(root, "transcriptions/link.md", 12) is False
    assert clinical.evidence_file_status(None, "transcriptions/a.md", 12) is False


def _legacy_digest(row):
    """The legacy assay fingerprint (app/assays.py result_hash with app/common.py digest)."""
    def serialize(value):
        if isinstance(value, Decimal):
            return str(value)
        if isinstance(value, (date, datetime)):
            return value.isoformat()
        raise TypeError
    fields = ("id", "test_name", "collection_date", "result_text", "unit", "reference_text", "specimen", "method",
              "laboratory", "accession", "evidence", "source_sha256", "source_path", "intake_proposal_sha256")
    snapshot = {field: row.get(field) for field in fields}
    snapshot["document_id"] = str(row["document_id"])
    snapshot = json.loads(json.dumps(snapshot, default=serialize))
    canonical = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def test_result_fingerprint_matches_the_legacy_algorithm():
    row = {"id": 7, "document_id": "00000000-0000-4000-8000-000000000007", "test_name": "Synthetic analyte ü",
           "collection_date": date(2024, 1, 2), "result_text": "< 0.5", "unit": "mg/L", "reference_text": None,
           "specimen": "serum", "method": None, "laboratory": "Lab", "accession": None,
           "evidence": {"page": 1, "source_text": "Synthetic analyte < 0.5", "score": 0.25},
           "source_sha256": "a" * 64, "source_path": "intake/x.pdf", "intake_proposal_sha256": "b" * 64,
           "subject_key": "default"}
    assert clinical.result_fingerprint(row) == _legacy_digest(row)


def test_mapping_context_is_exact():
    row = {"test_name": "A", "unit": "mg/L", "specimen": None, "method": None, "laboratory": "L",
           "reference_text": None}
    context = {"alias": "A", "unit": "mg/L", "specimen": None, "method": None, "laboratory": "L",
               "reference_text": None}
    assert clinical._context_matches(context, row)
    assert clinical._context_matches({k: v for k, v in context.items() if v is not None}, row)
    assert not clinical._context_matches({**context, "unit": None}, row)  # null is not a wildcard
    assert not clinical._context_matches({**context, "extra": 1}, row)
    assert not clinical._context_matches("A", row)


@pytest.mark.parametrize("start, end", [("2024-02-01", "2024-01-01"), ("2024-1-1", None), ("2024-02-30", None),
                                        (20240101, None)])
def test_invalid_date_ranges(start, end):
    with pytest.raises((ValueError, TypeError)):
        clinical.date_range(start, end)


@pytest.mark.parametrize("metric", ["Lab.x", "lab x", "lab;drop", "", "1lab", "l" * 201, None])
def test_invalid_metrics(metric):
    with pytest.raises(ValueError):
        clinical.check_metric(metric)


def test_media_types():
    assert clinical.media_type_for("originals/a.PDF") == "application/pdf"
    assert clinical.media_type_for("transcriptions/a.md") == "text/markdown; charset=utf-8"
    assert clinical.media_type_for("a.html") is None and clinical.media_type_for("a.svg") is None


# ---- Agent envelope, smoke shapes ----------------------------------------------------------

def test_envelope_keeps_exact_values():
    status, payload = envelope_or_error(result=[{"value_num": Decimal("5.10"), "day": date(2024, 1, 2),
                                                 "at": datetime(2024, 1, 2, 3, 4, tzinfo=timezone.utc)}])
    assert status == 200
    assert payload == {"data": [{"value_num": "5.10", "day": "2024-01-02", "at": "2024-01-02T03:04:00+00:00"}],
                       "empty": False}
    assert envelope_or_error(result=[]) == (200, {"data": [], "empty": True})
    assert envelope_or_error(result=["x" * 600000]) == (413, {"error": "response_too_large_reduce_limit"})
    assert envelope_or_error(exc=ValueError("secret detail")) == (400, {"error": "invalid_request"})
    assert envelope_or_error(exc=psycopg.OperationalError("secret")) == (503, {"error": "data_unavailable"})
    assert envelope_or_error(exc=RuntimeError("secret")) == (500, {"error": "internal_error"})


def test_smoke_shape_never_contains_values():
    payload = {"data": [{"metric": "lab.secret.value", "value_num": "123.4", "flags": {"note": "private"}}],
               "empty": False}
    text = json.dumps(shape(payload))
    assert "secret" not in text and "123.4" not in text and "private" not in text
    assert shape(payload) == {"data": {"list[1]": {"flags": "object[1]", "metric": "str", "value_num": "str"}},
                              "empty": "bool"}


def test_unknown_mcp_arguments():
    call = {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
            "params": {"name": "medical_history", "arguments": {"metric": "lab.x", "sql": "x"}}}
    assert unknown_arguments(json.dumps(call).encode()) == (5,)
    call["params"]["arguments"] = {"metric": "lab.x", "limit": 1}
    assert unknown_arguments(json.dumps(call).encode()) is None
    assert unknown_arguments(b"not json") is None


# ---- Web routes (database down) -------------------------------------------------------------

PRINCIPALS = {
    "admin@example.com": Principal("admin", None),
    "user@example.com": Principal("user", "alex"),
    "reader@example.com": Principal("reader", "alex"),
}
WEB_PATHS = ("/api/overview", "/api/clinical/labs", "/api/clinical/labs/lab.synthetic.value/history",
             "/api/clinical/labs/lab.synthetic.value/summary", "/api/clinical/documents",
             "/api/clinical/documents/1", "/api/clinical/documents/1/original")


@pytest.fixture
def web(settings):
    with TestClient(create_app(settings, principals=FakePrincipals(PRINCIPALS))) as client:
        yield client


@pytest.mark.parametrize("path", WEB_PATHS)
@pytest.mark.parametrize("who, status", [("admin@example.com", 503), ("user@example.com", 503),
                                         ("reader@example.com", 503), ("stranger@example.com", 403)])
def test_clinical_routes_role_matrix_without_database(web, path, who, status):
    # Allowed roles reach the database (down here: 503); unknown identities never do.
    response = web.get(path, headers=google_headers(who))
    assert response.status_code == status, response.text
    if status == 403:
        assert response.json()["error"] == "no_access"


@pytest.mark.parametrize("path", WEB_PATHS)
def test_bound_roles_cannot_pick_another_subject(web, path):
    for who in ("user@example.com", "reader@example.com"):
        response = web.get(f"{path}?subject=default", headers=google_headers(who))
        assert response.status_code == 403 and response.json()["error"] == "subject_forbidden"


@pytest.mark.parametrize("path", ["/api/clinical/labs/Lab.X/history", "/api/clinical/labs/lab;x/summary",
                                  "/api/clinical/labs/lab.x/history?limit=101",
                                  "/api/clinical/labs/lab.x/history?start=2024-1-1",
                                  "/api/clinical/documents/0", "/api/clinical/documents/x/original",
                                  "/api/clinical/documents/1?limit=8001", "/api/clinical/documents?limit=0",
                                  "/api/clinical/documents?query=" + "q" * 201])
def test_malformed_clinical_parameters(web, path):
    response = web.get(path, headers=google_headers("reader@example.com"))
    assert response.status_code in (404, 422), response.text
    if response.status_code == 422:
        assert response.json()["error"] == "invalid_request"


def test_start_after_end_is_400(web):
    for path in ("/api/clinical/labs/lab.x/history", "/api/clinical/labs/lab.x/summary", "/api/clinical/documents"):
        response = web.get(f"{path}?start=2024-02-01&end=2024-01-01", headers=google_headers("reader@example.com"))
        assert response.status_code == 400 and response.json()["error"] == "invalid_filter"


def test_clinical_routes_are_read_only(web):
    for path in WEB_PATHS:
        response = web.post(path, headers=local_headers(), json={})
        assert response.status_code in (404, 405), path


# ---- Agent API (fake backend) ---------------------------------------------------------------

class FakeBackend:
    """Synthetic answers; records the calls it gets."""

    def __init__(self):
        self.calls = []

    def _record(self, name, *args):
        self.calls.append((name, args))

    def ready(self):
        return {"status": "ready"}

    def coverage(self):
        self._record("coverage")
        return [{"metric": f"lab.synthetic.m{i}", "count": 1} for i in range(3)]

    def history(self, *args):
        self._record("history", *args)
        return [{"metric": args[0], "value_num": Decimal("5.10"), "collection_date": date(2024, 1, 2),
                 "citations": []}]

    def summary(self, *args):
        self._record("summary", *args)
        return []

    def assay_history(self, *args):
        self._record("assay_history", *args)
        if args[0] is None and (args[1] or args[2]):
            raise ValueError("discover metrics before filtering dates")
        return [{"canonical_metric": "lab.synthetic.mapped"}]

    def documents(self, *args):
        self._record("documents", *args)
        return [{"document_id": 1, "path": "transcriptions/a.md"}]

    def read_document(self, *args):
        self._record("read_document", *args)
        return [{"document_id": args[0], "text": "x"}]

    def wellbeing_coverage(self):
        self._record("wellbeing_coverage")
        return []

    def wellbeing_history(self, *args):
        self._record("wellbeing_history", *args)
        return []

    def wellbeing_summary(self, *args):
        self._record("wellbeing_summary", *args)
        return []


AUTH = {"Authorization": "Bearer " + TOKEN}
MCP_HEADERS = {**AUTH, "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def agent_settings(base_env, **extra):
    return Settings.from_env({**base_env, "HEALTH_AGENT_ALLOWED_HOSTS": "testserver", **extra})


@pytest.fixture
def backend():
    return FakeBackend()


@pytest.fixture
def agent(base_env, backend):
    with TestClient(create_agent_app(agent_settings(base_env), backend=backend, token=TOKEN)) as client:
        yield client


def test_agent_paths_are_the_legacy_ones(agent):
    paths = {route.path for route in agent.app.routes if hasattr(route, "methods")}
    assert paths == LEGACY_REST_PATHS | {"/healthz"}
    assert POST_PATHS == LEGACY_REST_PATHS


def test_agent_health_needs_no_token(agent):
    response = agent.get("/healthz")
    assert response.status_code == 200 and response.json() == {"status": "alive"}
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer " + "x" * 43},
                                     {"Authorization": "Bearer " + TOKEN[:-1]}, {"Authorization": TOKEN},
                                     {"Authorization": "bearer " + TOKEN}])
def test_agent_token_required(agent, backend, headers):
    response = agent.post("/v1/coverage", headers=headers, json={})
    assert response.status_code == 401 and response.json() == {"error": "unauthorized"}
    assert response.headers["www-authenticate"] == "Bearer"
    assert agent.post("/mcp", headers={k: v for k, v in MCP_HEADERS.items() if k != "Authorization"} | headers,
                      json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 401
    assert backend.calls == []


def test_agent_boundary_refusals(agent):
    assert agent.post("/v1/coverage", headers={**AUTH, "Origin": "http://evil.test"}, json={}).json() == \
        {"error": "browser_origins_not_enabled"}
    assert agent.post("/v1/coverage?limit=1", headers=AUTH, json={}).status_code == 400
    response = agent.put("/v1/history", headers=AUTH, json={"metric": "lab.x"})
    assert response.status_code == 405 and response.headers["allow"] == "POST"
    assert agent.get("/v1/coverage", headers=AUTH).status_code == 405
    assert agent.post("/v1/documents", headers=AUTH, content=b"{" + b" " * 9000 + b"}",
                      ).json() == {"error": "request_too_large"}


@pytest.mark.parametrize("path, body", [
    ("/v1/history", {"metric": "lab.synthetic; DROP TABLE"}),
    ("/v1/history", {"metric": "lab.x", "limit": 101}),
    ("/v1/history", {"metric": "lab.x", "limit": "1"}),
    ("/v1/history", {"metric": "lab.x", "subject": "alex"}),
    ("/v1/coverage", {"limit": 1001}),
    ("/v1/documents", {"limit": 21}),
    ("/v1/document", {"document_id": 0}),
    ("/v1/document", {"document_id": 1, "limit": 8001}),
    ("/v1/ready", {"x": 1}),
])
def test_agent_schema_errors(agent, path, body):
    response = agent.post(path, headers=AUTH, json=body)
    assert response.status_code == 422 and response.json() == {"error": "invalid_request_schema"}


def test_agent_rest_envelopes(agent, backend):
    assert agent.post("/v1/ready", headers=AUTH, json={}).json() == {"data": {"status": "ready"}, "empty": False}
    assert agent.post("/v1/coverage", headers=AUTH, json={"limit": 2}).json() == {
        "data": {"items": [{"metric": "lab.synthetic.m0", "count": 1}, {"metric": "lab.synthetic.m1", "count": 1}],
                 "total": 3, "truncated": True}, "empty": False}
    history = agent.post("/v1/history", headers=AUTH, json={"metric": "lab.synthetic.x"}).json()
    assert history["data"][0]["value_num"] == "5.10" and history["data"][0]["collection_date"] == "2024-01-02"
    assert ("history", ("lab.synthetic.x", None, None, 100, False)) in backend.calls
    assert agent.post("/v1/summary", headers=AUTH, json={"metric": "lab.x"}).json() == {"data": [], "empty": True}
    assert agent.post("/v1/assays/history", headers=AUTH, json={"start": "2024-01-01"}).json() == \
        {"error": "invalid_request"}
    agent.post("/v1/documents", headers=AUTH, json={})
    agent.post("/v1/document", headers=AUTH, json={"document_id": 3})
    assert ("documents", ("", 20)) in backend.calls and ("read_document", (3, 0, 4000)) in backend.calls


def _rpc(agent, method, params=None, id_=1):
    body = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        body["params"] = params
    response = agent.post("/mcp", headers=MCP_HEADERS, json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _initialize(agent):
    return _rpc(agent, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "synthetic-test", "version": "1"}})


def test_mcp_server_identity(agent):
    result = _initialize(agent)["result"]
    assert result["serverInfo"]["name"] == "Private Health Evidence"
    assert "Missing data does not establish absence of disease" in result["instructions"]


def test_mcp_tool_list_is_unchanged(agent):
    _initialize(agent)
    tools = {tool["name"]: tool for tool in _rpc(agent, "tools/list")["result"]["tools"]}
    assert sorted(tools) == sorted(HERMES_TOOLS) and list(TOOL_NAMES) == HERMES_TOOLS
    for name, tool in tools.items():
        assert set(tool["inputSchema"].get("properties", {})) == MCP_ARGUMENTS[name], name
        assert tool["annotations"]["readOnlyHint"] is True
    history = tools["medical_history"]["inputSchema"]
    assert history["required"] == ["metric"]
    assert history["properties"]["limit"]["default"] == 20 and history["properties"]["limit"]["maximum"] == 100
    search = tools["medical_search_documents"]["inputSchema"]["properties"]["limit"]
    assert (search["default"], search["maximum"]) == (10, 20)
    read = tools["medical_read_document"]["inputSchema"]["properties"]["limit"]
    assert (read["default"], read["maximum"]) == (4000, 8000)
    assert tools["medical_coverage"]["inputSchema"]["properties"]["limit"]["maximum"] == 1000
    assert "required" not in tools["medical_assay_history"]["inputSchema"] or \
        tools["medical_assay_history"]["inputSchema"]["required"] == []


def test_mcp_tool_calls(agent, backend):
    _initialize(agent)
    result = _rpc(agent, "tools/call", {"name": "medical_history", "arguments": {"metric": "lab.synthetic.x"}})
    content = result["result"]["structuredContent"]
    assert content["data"][0]["value_num"] == "5.10" and content["empty"] is False
    assert ("history", ("lab.synthetic.x", None, None, 20, False)) in backend.calls
    coverage = _rpc(agent, "tools/call", {"name": "medical_coverage", "arguments": {"limit": 1}})
    assert coverage["result"]["structuredContent"]["data"]["truncated"] is True
    refused = _rpc(agent, "tools/call", {"name": "medical_history",
                                         "arguments": {"metric": "lab.x", "subject": "alex"}}, id_=9)
    assert refused == {"jsonrpc": "2.0", "id": 9, "error": {"code": -32602, "message": "Unknown tool argument"}}
    invalid = _rpc(agent, "tools/call", {"name": "medical_assay_history", "arguments": {"end": "2024-01-01"}})
    assert invalid["result"]["structuredContent"] == {"error": "invalid_request"}


def test_mcp_refuses_unknown_hosts(base_env, backend):
    settings = agent_settings(base_env, HEALTH_AGENT_ALLOWED_HOSTS="medical-api:8000")
    with TestClient(create_agent_app(settings, backend=backend, token=TOKEN)) as client:
        response = client.post("/mcp", headers=MCP_HEADERS, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert response.status_code == 421 or response.status_code == 400


def test_agent_rate_limit_is_per_client(base_env, backend):
    app = create_agent_app(agent_settings(base_env, HEALTH_AGENT_RATE_LIMIT="3"), backend=backend, token=TOKEN)
    # One lifespan per app (the MCP session manager runs once); the second client needs none.
    second = TestClient(app, client=("192.0.2.2", 1000))
    with TestClient(app, client=("192.0.2.1", 1000)) as first:
        assert [first.post("/v1/summary", headers=AUTH, json={"metric": "lab.x"}).status_code
                for _ in range(4)] == [200, 200, 200, 429]
        assert first.post("/v1/summary", headers=AUTH, json={"metric": "lab.x"}).headers["retry-after"] == "60"
        assert second.post("/v1/summary", headers=AUTH, json={"metric": "lab.x"}).status_code == 200
        assert first.get("/healthz").status_code == 200  # liveness is never limited


def test_agent_token_file_is_required(base_env, tmp_path):
    with pytest.raises(ConfigError):
        read_agent_token(Settings.from_env({**base_env, "HEALTH_AGENT_TOKEN_FILE": str(tmp_path / "missing")}))
    (tmp_path / "short").write_text("short-token\n")
    with pytest.raises(ConfigError):
        create_agent_app(Settings.from_env({**base_env, "HEALTH_AGENT_TOKEN_FILE": str(tmp_path / "short")}))
    (tmp_path / "good").write_text(TOKEN + "\n")
    assert read_agent_token(Settings.from_env({**base_env, "HEALTH_AGENT_TOKEN_FILE": str(tmp_path / "good")})) == TOKEN
    # The legacy secret document (private/secrets/medical_api_token.json) works unchanged.
    (tmp_path / "legacy.json").write_text(json.dumps({"medical_api_token": TOKEN}))
    assert read_agent_token(Settings.from_env({**base_env,
                                               "HEALTH_AGENT_TOKEN_FILE": str(tmp_path / "legacy.json")})) == TOKEN
    for bad in ({"other": TOKEN}, {"medical_api_token": TOKEN, "x": "y"}, {"medical_api_token": "short"}, [TOKEN]):
        (tmp_path / "bad.json").write_text(json.dumps(bad))
        with pytest.raises(ConfigError) as refused:
            read_agent_token(Settings.from_env({**base_env, "HEALTH_AGENT_TOKEN_FILE": str(tmp_path / "bad.json")}))
        assert TOKEN not in str(refused.value)


def test_agent_settings_validation(base_env):
    with pytest.raises(ConfigError):
        Settings.from_env({**base_env, "HEALTH_AGENT_SUBJECT": "Not A Key"})
    with pytest.raises(ConfigError):
        Settings.from_env({**base_env, "HEALTH_AGENT_URL": "ftp://medical-api"})
    with pytest.raises(ConfigError):
        Settings.from_env({**base_env, "HEALTH_AGENT_TOKEN": TOKEN})  # values are never passed directly
    settings = Settings.from_env(base_env)
    assert settings.agent_subject is None and settings.agent_bind_port == 8000
    assert "medical-api:8000" in settings.agent_allowed_hosts


# ---- CLI ------------------------------------------------------------------------------------

def test_cli_read_commands():
    _, parsers = build_parser()
    for name in ("clinical coverage", "clinical history", "clinical summary", "documents search", "documents show"):
        text = parsers[name].format_help()
        assert "--subject" in text and "--json" in text and "health_web_read" in text and "Changes data: no" in text
    assert "--include-unverified" in parsers["clinical history"].format_help()
    for name in ("agent serve", "agent smoke"):
        assert name in parsers
    assert "Changes data: no" in parsers["agent smoke"].format_help()


def test_cli_rejects_bad_metric():
    parser, _ = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["clinical", "history", "Lab;x"])
