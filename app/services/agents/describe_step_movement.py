"""describe_step_movement: spells out how a step moves, for generate_step_video.

A step says only "Burpees". Left to fill in the rest, a video model skips parts
of the movement or moves the same side twice, so this agent writes it out.
"""

from pydantic import BaseModel, ConfigDict, Field

from app.core.config import MovementPace
from app.services.agents.spec import AgentSpec


class DescribeStepMovementInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifact_title: str = Field(min_length=1)
    artifact_description: str
    step_text: str = Field(min_length=1)


class StepMovement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    movement: str
    # How long the video to draw needs to be. The video route limits it.
    seconds: int
    # How much faster the clip then plays.
    pace: MovementPace


AGENT = AgentSpec(
    name="describe_step_movement",
    input_model=DescribeStepMovementInput,
    output_model=StepMovement,
)
