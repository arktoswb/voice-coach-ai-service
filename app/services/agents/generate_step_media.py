"""generate_step_image and generate_step_video: draw one step of an artifact.

Both take the step, what its artifact is about, and the reference image whose
character and style to draw with. Their prompts and image routes are in their
configs, of the same names. The step's answer is not in the input, so a
picture cannot give it away.

A video also takes the movement spelled out, its length and its pace. What the input
leaves out comes from describe_step_movement, called first.
"""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.core.config import MediaKind, MovementPace
from app.services.agents import describe_step_movement
from app.services.agents.describe_step_movement import (
    DescribeStepMovementInput,
    StepMovement,
)
from app.services.agents.spec import AgentSpec, ClipPlan, GeneratedMedia, RunOther
from app.services.media.store import ImageReference


class GenerateStepMediaInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifact_title: str = Field(min_length=1)
    artifact_description: str
    step_text: str = Field(min_length=1)
    reference: ImageReference


class GenerateStepVideoInput(GenerateStepMediaInput):
    movement: str | None = Field(default=None, min_length=1)
    seconds: int | None = Field(default=None, ge=1)
    pace: MovementPace | None = None


def _reference(agent_input: Any) -> ImageReference:
    assert isinstance(agent_input, GenerateStepMediaInput)
    return agent_input.reference


def _clip(agent_input: Any) -> ClipPlan:
    assert isinstance(agent_input, GenerateStepVideoInput)
    seconds, pace = agent_input.seconds, agent_input.pace
    assert seconds is not None and pace is not None  # _with_movement
    return ClipPlan(seconds, pace)


def _with_movement(agent_input: Any, run_other: RunOther) -> BaseModel:
    assert isinstance(agent_input, GenerateStepVideoInput)
    if agent_input.movement and agent_input.seconds and agent_input.pace:
        return agent_input
    described = run_other(
        describe_step_movement.AGENT.name,
        DescribeStepMovementInput(
            artifact_title=agent_input.artifact_title,
            artifact_description=agent_input.artifact_description,
            step_text=agent_input.step_text,
        ),
    )
    assert isinstance(described, StepMovement)
    return agent_input.model_copy(
        update={
            "movement": agent_input.movement or described.movement,
            "seconds": agent_input.seconds or described.seconds,
            "pace": agent_input.pace or described.pace,
        }
    )


IMAGE_AGENT = AgentSpec(
    name="generate_step_image",
    input_model=GenerateStepMediaInput,
    output_model=GeneratedMedia,
    reference_of=_reference,
)
VIDEO_AGENT = AgentSpec(
    name="generate_step_video",
    input_model=GenerateStepVideoInput,
    output_model=GeneratedMedia,
    reference_of=_reference,
    complete_input=_with_movement,
    clip_of=_clip,
)

AGENT_OF_KIND = {
    MediaKind.IMAGE: IMAGE_AGENT.name,
    MediaKind.VIDEO: VIDEO_AGENT.name,
}
