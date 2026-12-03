from fastapi import APIRouter
from pydantic import BaseModel

from app.core.config import VersionStatus
from app.core.deps import ConfigDep

router = APIRouter()


class HealthResponse(BaseModel):
    status: str
    service: str
    api_version: str
    api_version_status: VersionStatus
    accepted_client_versions: list[str]


@router.get("/health")
def health(config: ConfigDep) -> HealthResponse:
    versions = config.versions
    return HealthResponse(
        status="ok",
        service=config.server.service_name,
        api_version=versions.current.version,
        api_version_status=versions.current.status,
        accepted_client_versions=versions.accepted,
    )
