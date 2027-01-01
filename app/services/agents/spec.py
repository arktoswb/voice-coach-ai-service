"""What an agent is in code: a name, an input model and an output model.

Everything else about an agent, its effort and prompts, is in its config. The
output model is the schema the provider must answer in, and the core validates
the answer against it. Output models forbid extra fields and give every field
without a default, so they work as strict JSON schemas.

An agent that draws sets reference_of, and its output is GeneratedMedia: the
core saves the image or video the provider answers with and fills it in.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict

from app.core.config import AgentConfig, AppConfig, MediaKind, PromptText
from app.services.media.store import ImageReference

INPUT_JSON = "input_json"


class GeneratedMedia(BaseModel):
    """The output of an agent that draws: the media row of its image or video."""

    model_config = ConfigDict(extra="forbid")

    media_id: str
    kind: MediaKind


@dataclass(frozen=True)
class AgentSpec:
    name: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    # Values for input fields left out of a JSON input, as the scripts and
    # web tools give it, so a hand-written input can skip what the service
    # would fill in from config.
    input_defaults: Callable[[AppConfig], dict[str, Any]] | None = None
    # For an agent that draws: the reference image its input names.
    reference_of: Callable[[BaseModel], ImageReference] | None = None


@dataclass(frozen=True)
class Prompt:
    system: str
    user: str


def template_fields(template: str) -> set[str]:
    return set(PromptText(template).get_identifiers())


def render_prompt(
    config: AgentConfig, prompt_variant: str | None, agent_input: BaseModel
) -> Prompt:
    """The agent's prompts, or a prompt variant's, filled in from the input.
    ${field} becomes the input field and ${field.key} a key inside it: text as
    is, anything else as JSON."""
    system, user = config.system_prompt, config.user_prompt
    if prompt_variant is not None:
        variant = config.prompt_variants[prompt_variant]
        # Only null keeps the agent's prompt. An empty system prompt is a
        # variant without instructions.
        if variant.system_prompt is not None:
            system = variant.system_prompt
        if variant.user_prompt is not None:
            user = variant.user_prompt
    values = _values(agent_input.model_dump(mode="json"), "")
    values[INPUT_JSON] = agent_input.model_dump_json()
    return Prompt(
        system=PromptText(system).substitute(values),
        user=PromptText(user).substitute(values),
    )


def _values(data: dict[str, Any], prefix: str) -> dict[str, str]:
    """Every field and key inside it, at any depth, by its dotted name: text
    as is, anything else as JSON."""
    values: dict[str, str] = {}
    for key, value in data.items():
        name = f"{prefix}{key}"
        values[name] = value if isinstance(value, str) else json.dumps(value)
        if isinstance(value, dict):
            values.update(_values(value, f"{name}."))
    return values
