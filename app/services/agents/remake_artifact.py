"""remake_artifact: rewrites one coach artifact as the user asked.

It reads the artifact and the user's other artifacts that allow AI to read
them, and writes the whole document again with the change made, its remake
placeholders included. When the request no longer fits the artifact, it
writes a new artifact instead and sets new_artifact. The answer is repaired
with build_document() before it replaces the artifact or is saved as new.
Its rules are in its agent config, of the same name.
"""

from pydantic import BaseModel, ConfigDict, Field

from app.services.agents.create_artifact import input_defaults
from app.services.agents.spec import AgentSpec
from app.services.artifacts.document import ArtifactDraft, ArtifactRules


class RemakeArtifactInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # What the user typed in the remake box.
    prompt: str = Field(min_length=1)
    # The artifact to remake, as stored when the remake was asked for.
    artifact: ArtifactDraft
    # The user's other artifacts with ai_can_read on, newest first.
    context_artifacts: list[ArtifactDraft]
    rules: ArtifactRules


class RemakeArtifactOutput(ArtifactDraft):
    # True when the request no longer fits the artifact: the output is a new
    # artifact, saved next to the remade one, which stays unchanged.
    new_artifact: bool


AGENT = AgentSpec(
    name="remake_artifact",
    input_model=RemakeArtifactInput,
    output_model=RemakeArtifactOutput,
    input_defaults=input_defaults,
)
