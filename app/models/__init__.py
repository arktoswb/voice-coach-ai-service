"""DB models. Importing this package registers every table on Base.metadata,
which the migrations compare against."""

from app.models.agent_call import AgentCall, AgentCallSource, AgentCallStatus
from app.models.analytics_change import (
    AnalyticsChange,
    AnalyticsFeedState,
    ChangeOperation,
)
from app.models.artifact import Artifact
from app.models.feedback import ContactMessage, FeatureRequest
from app.models.session_log import SessionLog
from app.models.user import User

__all__ = [
    "AgentCall",
    "AgentCallSource",
    "AgentCallStatus",
    "Artifact",
    "AnalyticsChange",
    "AnalyticsFeedState",
    "ChangeOperation",
    "ContactMessage",
    "FeatureRequest",
    "SessionLog",
    "User",
]
