"""Agent API: token-authenticated read-only REST and MCP service for the Hermes agent
(``health-assist agent serve``). See app.py for the contract."""

from .app import create_app

__all__ = ["create_app"]
