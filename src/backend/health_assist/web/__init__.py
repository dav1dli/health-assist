"""Web backend: FastAPI app, request boundary, identity and authorization."""

from .app import create_app

__all__ = ["create_app"]
