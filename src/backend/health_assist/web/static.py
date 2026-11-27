"""Serve the built single-page app for every non-API path.

* An existing file under the static directory is served as is. Files under ``assets/``
  have content hashes in their names (Vite build), so they are cached for a year.
* Any other GET/HEAD path is a client-side route: ``index.html`` is returned with
  ``no-store`` so a new deployment is picked up immediately.
* ``/api/...`` paths that reached this app match no API route: 404 envelope.
* Without a static directory (API-only deployments, tests) every path is a 404.
"""

from __future__ import annotations

from pathlib import Path

from starlette.responses import FileResponse

from .errors import envelope

HASHED_ASSET_CACHE = "public, max-age=31536000, immutable"
OTHER_FILE_CACHE = "no-cache"


class SpaApp:
    """ASGI app mounted at ``/`` after the API routes."""

    def __init__(self, directory: Path | None):
        self.root = directory.resolve() if directory is not None and directory.is_dir() else None

    async def __call__(self, scope, receive, send):
        path = scope["path"]
        if path == "/api" or path.startswith("/api/") or self.root is None:
            return await envelope(404, "not_found", "Not found.")(scope, receive, send)
        if scope["method"] not in ("GET", "HEAD"):
            return await envelope(405, "method_not_allowed", "Method not allowed.")(scope, receive, send)
        response = self._file_response(path)
        await response(scope, receive, send)

    def _file_response(self, path: str):
        relative = path.lstrip("/")
        candidate = self._safe_file(relative) if relative else None
        if candidate is not None:
            cache = HASHED_ASSET_CACHE if relative.startswith("assets/") else OTHER_FILE_CACHE
            if candidate.name == "index.html":
                cache = "no-store"
            return FileResponse(candidate, headers={"Cache-Control": cache})
        if relative.startswith("assets/"):  # a missing asset is not a client-side route
            return envelope(404, "not_found", "Not found.")
        index = self.root / "index.html"
        if not index.is_file():
            return envelope(404, "not_found", "Not found.")
        return FileResponse(index, headers={"Cache-Control": "no-store"})

    def _safe_file(self, relative: str) -> Path | None:
        """The file for a URL path, only if it lies inside the static directory."""
        if "\x00" in relative or "\\" in relative:
            return None
        candidate = (self.root / relative).resolve()
        if not candidate.is_relative_to(self.root) or not candidate.is_file():
            return None
        return candidate
