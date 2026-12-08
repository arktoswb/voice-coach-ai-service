"""create_artifact: writes a new coach artifact from what the user asked for.

It reads the user's artifacts that allow AI to read them, to fit what the user
already has, and writes the whole document, its remake placeholders included.
The answer is repaired with build_document() before it is saved, like content
a client sends. Its rules are in its agent config, of the same name.
"""

from pydantic import BaseModel, ConfigDict, Field

from app.services.agents.spec import AgentSpec
from app.services.artifacts.document import ArtifactDraft, ArtifactRules


class CreateArtifactInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # What the user typed in the create box.
    prompt: str = Field(min_length=1)
    # The user's artifacts with ai_can_read on, newest first.
    context_artifacts: list[ArtifactDraft]
    rules: ArtifactRules


class CreateArtifactOutput(ArtifactDraft):
    pass


AGENT = AgentSpec(
    name="create_artifact",
    input_model=CreateArtifactInput,
    output_model=CreateArtifactOutput,
)
