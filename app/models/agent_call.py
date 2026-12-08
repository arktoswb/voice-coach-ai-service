from datetime import datetime
from enum import StrEnum

from sqlalchemy import ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, UTCDateTime, utc_now


class AgentCallStatus(StrEnum):
    SUCCEEDED = "succeeded"
    # The provider failed, timed out, or is not set up (no key, placeholder).
    PROVIDER_FAILED = "provider_failed"
    # The provider answered, but not with output that fits the agent's schema.
    INVALID_OUTPUT = "invalid_output"


class AgentCallSource(StrEnum):
    """What made the call, so analytics can tell user traffic from test runs."""

    SERVICE = "service"
    SCRIPT = "script"


class AgentCall(Base):
    """One call of an agent: what went in, what came out, and how it went.
    Analytics shows these as Agent Logs, and grouped by experiment and variant
    as A/B Agent Logs."""

    __tablename__ = "agent_calls"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utc_now)
    agent: Mapped[str] = mapped_column(String, index=True)
    experiment: Mapped[str | None] = mapped_column(String, index=True)
    variant: Mapped[str | None] = mapped_column(String)
    prompt_variant: Mapped[str | None] = mapped_column(String)
    route: Mapped[str] = mapped_column(String)
    provider: Mapped[str] = mapped_column(String)
    model: Mapped[str] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, index=True)
    latency_ms: Mapped[int] = mapped_column(Integer)
    tokens_input: Mapped[int | None] = mapped_column(Integer)
    tokens_output: Mapped[int | None] = mapped_column(Integer)
    # The agent's input as JSON.
    input: Mapped[str] = mapped_column(Text)
    # The prompts sent, as JSON: {"system": ..., "user": ...}.
    prompt: Mapped[str] = mapped_column(Text)
    # The provider's raw answer, kept even when it does not fit the schema.
    output: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String)
    # The user the call was made for. The log outlives a deleted user.
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
