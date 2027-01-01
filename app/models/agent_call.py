from datetime import datetime
from enum import StrEnum

from sqlalchemy import ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, UTCDateTime, utc_now
from app.models.analytics_change import JSON_TEXT


class AgentCallStatus(StrEnum):
    """How an agent call ended."""

    SUCCEEDED = "succeeded"
    # The provider failed, timed out, or is not set up (no key, placeholder).
    PROVIDER_FAILED = "provider_failed"
    # The provider answered, but not with output that fits the agent's schema,
    # or what it drew was discarded as the user was deleted meanwhile.
    INVALID_OUTPUT = "invalid_output"


class AgentCallSource(StrEnum):
    """What made the call, so analytics can tell user traffic from test runs."""

    # The service's own code, serving a client request.
    SERVICE = "service"
    # scripts/call_agent/ or web_tools/call_agent/.
    SCRIPT = "script"


class AgentCall(Base):
    """One call of an agent: what went in, what came out, and how it went.
    Analytics shows these as Agent Logs, and grouped by experiment and variant
    as A/B Agent Logs."""

    __tablename__ = "agent_calls"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # When the call ended and was logged.
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utc_now)
    # The agent's name, as in the registry and its agent config.
    agent: Mapped[str] = mapped_column(String, index=True)

    # Experiment fields: all null when no experiment ran. With an experiment,
    # one run of the agent is a control call, whose answer the caller got, and
    # one call per variant on the same input, made after the control and only
    # logged. A/B Agent Logs compares each variant call with its control call.
    # The experiment's id in the experiments config. A run is in at most one,
    # since an agent has at most one enabled experiment.
    experiment: Mapped[str | None] = mapped_column(String, index=True)
    # "control" for the control call, else the variant's id in the experiments
    # config.
    variant: Mapped[str | None] = mapped_column(String)
    # For a variant call, the control call it was compared with. Null for the
    # control call and for calls without an experiment.
    control_call_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_calls.id", ondelete="CASCADE"), index=True
    )
    # Which prompt templates built model_input: the name of one of the agent
    # config's prompt_variants, as the variant chose it. Null when the agent's
    # own system_prompt and user_prompt were used: no experiment, the control,
    # or a variant that changes only the route.
    prompt_variant: Mapped[str | None] = mapped_column(String)

    # Where the call went. route is the name of the entry in the routes config
    # that was used: the variant's route if it names one, otherwise the route
    # for the agent's effort. provider and model copy that route's values at
    # call time, so the log stays true after the config changes a route. The
    # route's other settings are in model_input.
    route: Mapped[str] = mapped_column(String)
    provider: Mapped[str] = mapped_column(String)
    model: Mapped[str] = mapped_column(String)

    # How it went.
    # An AgentCallStatus value.
    status: Mapped[str] = mapped_column(String, index=True)
    # Time spent on the provider call and output validation, in milliseconds.
    # Includes retries and the waits between them.
    latency_ms: Mapped[int] = mapped_column(Integer)
    # Token counts the provider reported. Null when it did not answer.
    tokens_input: Mapped[int | None] = mapped_column(Integer)
    tokens_output: Mapped[int | None] = mapped_column(Integer)

    # What went in and came out. The agent turns input into model_input; the
    # model answers with output.
    # The agent's input as JSON, as the caller gave it and after validation
    # against the agent's input model. The model never sees it as is.
    input: Mapped[str] = mapped_column(Text, info={JSON_TEXT: True})
    # Everything sent to the model but the model's name, as JSON:
    # {"system": ..., "user": ..., "settings": {...}}.
    # system and user are the messages, made by filling the prompt templates
    # (the agent's own, or prompt_variant's) with the fields of input. Agents
    # are single-turn: one system and one user message, no history.
    # settings are the route's settings at call time, with a variant's changes,
    # such as use_default_effort, reasoning_effort, max_output_tokens and
    # temperature. Every one is listed, even when null: a null setting was not
    # sent, and a null reasoning_effort with use_default_effort means the model
    # used its own default, recorded in default_effort when known.
    # An agent that draws also has "reference", the reference image sent, by
    # type and id, and the settings of its image route.
    model_input: Mapped[str] = mapped_column(Text, info={JSON_TEXT: True})
    # The provider's raw answer, kept even when it does not fit the schema.
    # For an agent that draws, the id and kind of the media row it was saved as.
    # Null when the provider did not answer.
    output: Mapped[str | None] = mapped_column(Text)
    # Why the call failed: the provider error or the schema validation error.
    # Null when it succeeded.
    error: Mapped[str | None] = mapped_column(Text)

    # Who and what made the call.
    # An AgentCallSource value.
    source: Mapped[str] = mapped_column(String)
    # The user the call was made for, if any. Also decides the experiment
    # variant, so a user keeps the same one. The log outlives a deleted user.
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
