"""provider_check: answers a question in one sentence. Checks that a provider,
its key and the agent call log work."""

from pydantic import BaseModel, ConfigDict, Field

from app.services.agents.spec import AgentSpec


class ProviderCheckInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1)


class ProviderCheckOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer: str


AGENT = AgentSpec(
    name="provider_check",
    input_model=ProviderCheckInput,
    output_model=ProviderCheckOutput,
)
