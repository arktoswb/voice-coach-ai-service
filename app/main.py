import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import AppConfig, load_config
from app.core.versioning import VersionCheckMiddleware
from app.routers import health, telemetry
from app.services.telemetry.store import TelemetryStore


def create_app(
    config: AppConfig | None = None, telemetry_store: TelemetryStore | None = None
) -> FastAPI:
    """Build the app. Loads and validates every config unless one is given, and
    stores telemetry where the telemetry config says unless a store is given."""
    config = config or load_config()
    # Does nothing when logging is already set up, as under pytest.
    logging.basicConfig(level=config.server.log_level, format=config.server.log_format)
    check = config.api.version_check

    app = FastAPI(title=config.server.title, version=config.versions.current.version)
    app.state.config = config
    app.state.telemetry_store = telemetry_store or TelemetryStore(
        config.telemetry.ingest.store_path
    )

    # Starlette runs the last added middleware first: CORS answers preflight
    # requests before the version check sees them.
    app.add_middleware(VersionCheckMiddleware, versions=config.versions, check=check)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.server.cors_allow_origins,
        allow_origin_regex=config.server.cors_allow_origin_regex,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=[check.service_api_version_header],
    )

    app.include_router(health.router, tags=["health"])
    app.include_router(telemetry.router, tags=["telemetry"])
    return app


app = create_app()


def run() -> None:
    """Entry point of `uv run serve`."""
    import uvicorn

    server = app.state.config.server
    uvicorn.run(
        "app.main:app", host=server.host, port=server.port, reload=server.reload
    )
