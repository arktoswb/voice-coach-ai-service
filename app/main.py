from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import AppConfig, load_config
from app.core.versioning import VersionCheckMiddleware
from app.routers import health


def create_app(config: AppConfig | None = None) -> FastAPI:
    """Build the app. Loads and validates every config unless one is given."""
    config = config or load_config()
    check = config.api.version_check

    app = FastAPI(title=config.server.title, version=config.versions.current.version)
    app.state.config = config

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
    return app


app = create_app()


def run() -> None:
    """Entry point of `uv run serve`."""
    import uvicorn

    server = app.state.config.server
    uvicorn.run(
        "app.main:app", host=server.host, port=server.port, reload=server.reload
    )
