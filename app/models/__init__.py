"""DB models. Importing this package registers every table on Base.metadata,
which the migrations compare against."""

from app.models.agent_call import AgentCall, AgentCallSource, AgentCallStatus
from app.models.artifact import Artifact, ArtifactRemake, RemakeSavedAs
from app.models.user import User

__all__ = [
    "AgentCall",
    "AgentCallSource",
    "AgentCallStatus",
    "Artifact",
    "ArtifactRemake",
    "RemakeSavedAs",
    "User",
]
