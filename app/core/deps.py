"""FastAPI dependencies shared by routers."""

from typing import Annotated

from fastapi import Depends, Request

from app.core.config import AppConfig
from app.services.telemetry.store import TelemetryStore


def get_config(request: Request) -> AppConfig:
    """The config the app loaded at startup."""
    config: AppConfig = request.app.state.config
    return config


ConfigDep = Annotated[AppConfig, Depends(get_config)]


def get_telemetry_store(request: Request) -> TelemetryStore:
    """Where accepted telemetry events are stored."""
    store: TelemetryStore = request.app.state.telemetry_store
    return store


TelemetryStoreDep = Annotated[TelemetryStore, Depends(get_telemetry_store)]
