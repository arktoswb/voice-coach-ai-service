"""Every agent the service can run, by name. Each agent lives in its own file
in this folder and has a config of the same name. A test checks that the two
agree."""

from app.services.agents import (
    create_artifact,
    describe_step_movement,
    generate_step_media,
    provider_check,
    remake_artifact,
)
from app.services.agents.spec import AgentSpec

AGENTS: dict[str, AgentSpec] = {
    agent.name: agent
    for agent in [
        provider_check.AGENT,
        create_artifact.AGENT,
        remake_artifact.AGENT,
        describe_step_movement.AGENT,
        generate_step_media.IMAGE_AGENT,
        generate_step_media.VIDEO_AGENT,
    ]
}


def get_agent(name: str) -> AgentSpec | None:
    return AGENTS.get(name)
