"""Web app factory.

``create_app()`` builds the FastAPI app without touching the database: settings are
checked, proxy tokens read, routers registered and every route's access requirement
verified. Database pools are created on first use, so the app starts (and reports
``database: unavailable``) while PostgreSQL is down.

Run it with ``health-assist web serve`` (binds to HEALTH_BIND_HOST:HEALTH_BIND_PORT).
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI

from .. import __version__, migrate
from ..config import Settings
from ..db import Database
from . import errors
from .authorization import check_route_requirements
from .identity import ProxyTokens
from .middleware import BoundaryMiddleware
from .principals import DatabasePrincipals, PrincipalDirectory
from .routers import (admin_access, admin_data, admin_device_sync, admin_ops, clinical, clinical_stats, intake,
                      overview, profile, subjects, system, wellbeing)
from .static import SpaApp

ROUTERS = (system.public, system.identified, subjects.router, profile.read_router, profile.write_router,
           overview.router, clinical.router, wellbeing.read_router, wellbeing.write_router, admin_ops.router,
           admin_data.router, admin_access.router, intake.read_router, intake.write_router,
           clinical_stats.read_router, clinical_stats.write_router, admin_device_sync.router)


def create_app(
    settings: Settings | None = None,
    *,
    database: Database | None = None,
    principals: PrincipalDirectory | None = None,
    extra_routers=(),
) -> FastAPI:
    """Build the app. ``principals`` and ``extra_routers`` exist for tests (a fake
    principal directory; routes used to exercise the role matrix)."""
    settings = settings or Settings.from_env()
    settings.check_web()
    migrate.discover(settings.resolved_schema_dir())  # fail now if the schema files are missing
    tokens = ProxyTokens(settings)
    database = database or Database(settings, application="web")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield  # no database work at start-up
        database.close()

    app = FastAPI(title="Health Assist", version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.database = database
    app.state.principals = principals or DatabasePrincipals(database, settings.principal_cache_seconds)

    errors.install(app)
    app.add_middleware(BoundaryMiddleware, settings=settings, tokens=tokens)
    for router in (*ROUTERS, *extra_routers):
        app.include_router(router)
    app.mount("/", SpaApp(settings.static_dir))
    check_route_requirements(app)
    return app
