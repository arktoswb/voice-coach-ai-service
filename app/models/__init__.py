"""DB models. Importing this package registers every table on Base.metadata,
which the migrations compare against."""

from app.models.agent_call import AgentCall, AgentCallSource, AgentCallStatus
from app.models.artifact import Artifact
from app.models.change import Change, ChangeFeedState, ChangeOperation
from app.models.feedback import ContactMessage, FeatureRequest
from app.models.session_log import SessionLog
from app.models.telemetry_event import TelemetryEvent
from app.models.user import User

__all__ = [
    "AgentCall",
    "AgentCallSource",
    "AgentCallStatus",
    "Artifact",
    "Change",
    "ChangeFeedState",
    "ChangeOperation",
    "ContactMessage",
    "FeatureRequest",
    "SessionLog",
    "TelemetryEvent",
    "User",
]
