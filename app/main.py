import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import AppConfig, load_config
from app.core.database import make_engine, make_session_factory, upgrade
from app.core.errors import ApiError, handle_api_error
from app.core.versioning import VersionCheckMiddleware
from app.routers import (
    analytics,
    artifact_tasks,
    artifacts,
    content,
    feedback,
    health,
    session_log,
    speech,
    step_media,
    telemetry,
    users,
)
from app.services.agents.providers import Providers, make_providers
from app.services.analytics_change_feed.pruner import AnalyticsChangeFeedPruner
from app.services.analytics_change_feed.recorder import check_entities
from app.services.artifacts.tasks import ArtifactTasks
from app.services.speech.google import GoogleSpeech, Synthesizer
from app.services.speech.service import SpeechService
from app.services.step_media.tasks import StepMediaTasks
from app.services.telemetry.store import TelemetryStore


def create_app(
    config: AppConfig | None = None,
    telemetry_store: TelemetryStore | None = None,
    providers: Providers | None = None,
    synthesizer: Synthesizer | None = None,
) -> FastAPI:
    """Build the app. Loads and validates every config unless one is given,
    stores telemetry in the app's DB unless a store is given,
    calls the providers of the routes config unless providers are given, and
    Google text to speech unless a synthesizer is given.
    The DB is migrated to the latest schema when the app starts, not here."""
    config = config or load_config()
    # Does nothing when logging is already set up, as under pytest.
    logging.basicConfig(level=logging.INFO, format=config.server.log_format)
    check = config.api.version_check
    check_entities(config)

    engine = make_engine(config.database.resolved_url)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        upgrade(engine)
        app.state.analytics_change_feed_pruner.start()
        yield
        app.state.analytics_change_feed_pruner.stop()
        app.state.artifact_tasks.shutdown()
        app.state.step_media_tasks.shutdown()
        app.state.speech.close()
        engine.dispose()

    app = FastAPI(
        title=config.server.title,
        version=config.versions.current.version,
        lifespan=lifespan,
    )
    app.state.config = config
    app.state.session_factory = make_session_factory(engine)
    providers = providers if providers is not None else make_providers(config)
    app.state.artifact_tasks = ArtifactTasks(
        config, app.state.session_factory, providers
    )
    app.state.step_media_tasks = StepMediaTasks(
        config, app.state.session_factory, providers
    )
    app.state.speech = SpeechService(
        config, synthesizer if synthesizer is not None else GoogleSpeech(config)
    )
    app.state.telemetry_store = telemetry_store or TelemetryStore(
        config, app.state.session_factory
    )
    app.state.analytics_change_feed_pruner = AnalyticsChangeFeedPruner(
        config, app.state.session_factory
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
    app.include_router(users.router, tags=["users"])
    app.include_router(artifacts.router, tags=["artifacts"])
    app.include_router(artifact_tasks.router, tags=["artifact tasks"])
    app.include_router(step_media.router, tags=["step media"])
    app.include_router(content.router, tags=["content"])
    app.include_router(session_log.router, tags=["session log"])
    app.include_router(speech.router, tags=["speech"])
    app.include_router(feedback.router, tags=["feedback"])
    app.include_router(analytics.router, tags=["analytics"])
    app.add_exception_handler(ApiError, handle_api_error)
    return app


app = create_app()


def run() -> None:
    """Entry point of `uv run serve`."""
    import uvicorn

    server = app.state.config.server
    uvicorn.run(
        "app.main:app", host=server.host, port=server.port, reload=server.reload
    )
