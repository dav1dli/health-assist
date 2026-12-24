"""``web`` group: run the web backend."""

from __future__ import annotations

from .registry import Command, no_arguments


def _serve(args, settings) -> int:
    import uvicorn

    from ..web import create_app

    app = create_app(settings)  # fails here (before binding) on bad settings
    uvicorn.run(app, host=settings.bind_host, port=settings.bind_port, workers=1,
                proxy_headers=False, server_header=False, access_log=False, log_config=None,
                log_level=settings.log_level.lower())
    return 0


COMMANDS = (
    Command(
        group="web", name="serve",
        summary="Run the web backend (API and built UI) on HEALTH_BIND_HOST:HEALTH_BIND_PORT.",
        description="Builds the app (checks settings, proxy tokens and that every route declares its access "
                    "requirement) and serves it with uvicorn: one worker, no proxy-header rewriting, no "
                    "server header, no access log. It starts even when the database is down; requests then "
                    "get 503 database_unavailable and /api/status reports unavailable. Reads use "
                    "health_web_read, writes health_web_write; data changes only on behalf of user and admin requests.",
        login="health_web_read, health_web_write", changes_data=True,
        examples=("health-assist web serve",
                  "HEALTH_DEV_IDENTITY=local:dev HEALTH_STATIC_DIR=src/web/dist health-assist web serve"),
        arguments=no_arguments, run=_serve,
    ),
)
