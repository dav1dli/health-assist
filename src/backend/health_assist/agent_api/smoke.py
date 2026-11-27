"""``agent smoke``: call every REST endpoint and MCP tool of a running agent API.

Parameters are synthetic (metric identifiers that do not exist, an empty document
query, limit 1), so no clinical value is requested on purpose; whatever comes back is
reduced to its *shape* (keys, types, list lengths) before printing. Tokens and values
are never printed. Also checks the refusals: no token, wrong token, wrong method, query
string, invalid metric, over-limit, and an unknown MCP tool argument.
"""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.error
import urllib.request
from dataclasses import dataclass

from .mcp_server import TOOL_NAMES

SYNTHETIC_METRIC = "lab.smoke.synthetic"
SYNTHETIC_WELLBEING_METRIC = "wellbeing.smoke.synthetic"
TIMEOUT = 20


def shape(value, depth: int = 0):
    """Keys, types and lengths of a JSON value; never the values themselves."""
    if isinstance(value, dict):
        if depth >= 3:
            return f"object[{len(value)}]"
        return {key: shape(item, depth + 1) for key, item in sorted(value.items())}
    if isinstance(value, list):
        if not value:
            return "list[0]"
        first = shape(value[0], depth + 1)
        return {f"list[{len(value)}]": first} if isinstance(first, dict) else f"list[{len(value)}] of {first}"
    if value is None:
        return "null"
    return type(value).__name__


@dataclass
class Check:
    name: str
    ok: bool
    status: object
    shape: object = None


class Smoke:
    def __init__(self, base_url: str, token: str):
        self.base = base_url.rstrip("/")
        self.token = token
        self.checks: list[Check] = []

    # ---- REST -----------------------------------------------------------------------------

    def request(self, path: str, body=None, *, method: str = "POST", auth: str = "valid"):
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if auth == "valid":
            headers["Authorization"] = "Bearer " + self.token
        elif auth == "invalid":
            headers["Authorization"] = "Bearer synthetic-invalid-token-" + "x" * 30
        data = json.dumps(body).encode() if body is not None else None
        call = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(call, timeout=TIMEOUT) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            try:
                return error.code, json.load(error)
            except ValueError:
                return error.code, None

    def expect(self, name: str, expected_status: int, path: str, body=None, *, data_type=None, **kwargs):
        status, payload = self.request(path, body, **kwargs)
        ok = status == expected_status
        if ok and data_type is not None:
            ok = isinstance(payload, dict) and isinstance(payload.get("data"), data_type) and "empty" in payload
        self.checks.append(Check(name, ok, status, shape(payload)))
        return payload if ok else None

    def rest(self) -> int | None:
        self.expect("healthz without token", 200, "/healthz", method="GET", auth="none")
        self.expect("coverage without token refused", 401, "/v1/coverage", {}, auth="none")
        self.expect("coverage with a wrong token refused", 401, "/v1/coverage", {}, auth="invalid")
        self.expect("ready", 200, "/v1/ready", {}, data_type=dict)
        self.expect("coverage", 200, "/v1/coverage", {"limit": 1}, data_type=dict)
        self.expect("history", 200, "/v1/history", {"metric": SYNTHETIC_METRIC, "limit": 1}, data_type=list)
        self.expect("summary", 200, "/v1/summary", {"metric": SYNTHETIC_METRIC}, data_type=list)
        found = self.expect("documents", 200, "/v1/documents", {"query": "", "limit": 1}, data_type=list)
        document_id = found["data"][0]["document_id"] if found and found["data"] else 1
        self.expect("document", 200, "/v1/document", {"document_id": document_id, "limit": 1}, data_type=list)
        self.expect("assays/history", 200, "/v1/assays/history", {"limit": 1}, data_type=list)
        self.expect("wellbeing/coverage", 200, "/v1/wellbeing/coverage", {"limit": 1}, data_type=dict)
        self.expect("wellbeing/history", 200, "/v1/wellbeing/history",
                    {"metric": SYNTHETIC_WELLBEING_METRIC, "limit": 1}, data_type=list)
        self.expect("wellbeing/summary", 200, "/v1/wellbeing/summary", {"metric": SYNTHETIC_WELLBEING_METRIC},
                    data_type=list)
        self.expect("wrong method refused", 405, "/v1/history", {"metric": SYNTHETIC_METRIC}, method="PUT")
        self.expect("query string refused", 400, "/v1/coverage?limit=1", {})
        self.expect("invalid metric refused", 422, "/v1/history", {"metric": "lab.synthetic; DROP TABLE"})
        self.expect("over-limit refused", 422, "/v1/history", {"metric": SYNTHETIC_METRIC, "limit": 101})
        return document_id

    # ---- MCP ------------------------------------------------------------------------------

    async def mcp(self, document_id: int) -> None:
        import httpx2
        from mcp import Client
        from mcp.client.streamable_http import streamable_http_client

        calls = {
            "medical_coverage": {"limit": 1},
            "medical_history": {"metric": SYNTHETIC_METRIC, "limit": 1},
            "medical_summary": {"metric": SYNTHETIC_METRIC},
            "medical_assay_history": {"limit": 1},
            "wellbeing_coverage": {"limit": 1},
            "wellbeing_history": {"metric": SYNTHETIC_WELLBEING_METRIC, "limit": 1},
            "wellbeing_summary": {"metric": SYNTHETIC_WELLBEING_METRIC},
            "medical_search_documents": {"query": "", "limit": 1},
            "medical_read_document": {"document_id": document_id, "limit": 1},
        }
        http_client = httpx2.AsyncClient(headers={"Authorization": "Bearer " + self.token}, timeout=TIMEOUT)
        async with http_client, Client(streamable_http_client(self.base + "/mcp", http_client=http_client)) as client:
            tools = await client.list_tools()
            names = {tool.name for tool in getattr(tools, "tools", tools)}
            self.checks.append(Check("mcp tools/list", names == set(TOOL_NAMES), "ok" if names == set(TOOL_NAMES)
                                     else "mismatch", sorted(names)))
            for name, arguments in calls.items():
                result = await client.call_tool(name, arguments)
                content = getattr(result, "structured_content", None)
                ok = isinstance(content, dict) and "data" in content and "error" not in content
                self.checks.append(Check(f"mcp {name}", ok, "ok" if ok else "error", shape(content)))
            try:
                await client.call_tool("medical_coverage", {"limit": 1, "unexpected": True})
                refused = False
            except Exception:  # the SDK raises on a JSON-RPC error
                refused = True
            self.checks.append(Check("mcp unknown argument refused", refused, "refused" if refused else "accepted"))

    def run(self) -> bool:
        document_id = self.rest()
        try:
            asyncio.run(self.mcp(document_id or 1))
        except Exception as exc:
            self.checks.append(Check("mcp session", False, type(exc).__name__))
        return all(check.ok for check in self.checks)


def run_smoke(base_url: str, token: str, out=print) -> bool:
    """Run every check and print one line per check plus a summary; True when all pass."""
    for name in ("mcp", "httpx", "httpx2", "httpcore", "httpcore2"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    smoke = Smoke(base_url, token)
    passed = smoke.run()
    for check in smoke.checks:
        out(f"{'ok  ' if check.ok else 'FAIL'} {check.name}: {check.status}"
            + (f" {json.dumps(check.shape, sort_keys=True)}" if check.shape is not None else ""))
    out(json.dumps({"status": "passed" if passed else "failed", "checks": len(smoke.checks),
                    "failed": [check.name for check in smoke.checks if not check.ok]}))
    return passed
