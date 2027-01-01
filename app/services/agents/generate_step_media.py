"""generate_step_image and generate_step_video: draw one step of an artifact.

Both take the step, what its artifact is about, and the reference image whose
style to draw with, and whose character when the step is done with the body.
Their prompts and image routes are in their configs, of the same names. The
step's answer is not in the input, so a picture cannot give it away.
"""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.core.config import MediaKind
from app.services.agents.spec import AgentSpec, GeneratedMedia
from app.services.media.store import ImageReference


class GenerateStepMediaInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifact_title: str = Field(min_length=1)
    artifact_description: str
    step_text: str = Field(min_length=1)
    reference: ImageReference


def _reference(agent_input: Any) -> ImageReference:
    assert isinstance(agent_input, GenerateStepMediaInput)
    return agent_input.reference


IMAGE_AGENT = AgentSpec(
    name="generate_step_image",
    input_model=GenerateStepMediaInput,
    output_model=GeneratedMedia,
    reference_of=_reference,
)
VIDEO_AGENT = AgentSpec(
    name="generate_step_video",
    input_model=GenerateStepMediaInput,
    output_model=GeneratedMedia,
    reference_of=_reference,
)

AGENT_OF_KIND = {
    MediaKind.IMAGE: IMAGE_AGENT.name,
    MediaKind.VIDEO: VIDEO_AGENT.name,
}
