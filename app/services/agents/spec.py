"""What an agent is in code: a name, an input model and an output model.

Everything else about an agent, its effort and prompts, is in its config. The
output model is the schema the provider must answer in, and the core validates
the answer against it. Output models forbid extra fields and give every field
without a default, so they work as strict JSON schemas.
"""

import json
from dataclasses import dataclass
from string import Template

from pydantic import BaseModel

from app.core.config import AgentConfig

INPUT_JSON = "input_json"


@dataclass(frozen=True)
class AgentSpec:
    name: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]


@dataclass(frozen=True)
class Prompt:
    system: str
    user: str


def template_fields(template: str) -> set[str]:
    return set(Template(template).get_identifiers())


def render_prompt(
    config: AgentConfig, prompt_variant: str | None, agent_input: BaseModel
) -> Prompt:
    """The agent's prompts, or a prompt variant's, filled in from the input.
    ${field} becomes the input field: text as is, anything else as JSON."""
    system, user = config.system_prompt, config.user_prompt
    if prompt_variant is not None:
        variant = config.prompt_variants[prompt_variant]
        system = variant.system_prompt or system
        user = variant.user_prompt or user
    data = agent_input.model_dump(mode="json")
    values = {
        key: value if isinstance(value, str) else json.dumps(value)
        for key, value in data.items()
    }
    values[INPUT_JSON] = agent_input.model_dump_json()
    return Prompt(
        system=Template(system).substitute(values),
        user=Template(user).substitute(values),
    )
