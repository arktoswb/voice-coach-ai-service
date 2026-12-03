"""FastAPI dependencies shared by routers."""

from typing import Annotated

from fastapi import Depends, Request

from app.core.config import AppConfig


def get_config(request: Request) -> AppConfig:
    """The config the app loaded at startup."""
    config: AppConfig = request.app.state.config
    return config


ConfigDep = Annotated[AppConfig, Depends(get_config)]
