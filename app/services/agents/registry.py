"""Every agent the service can run, by name. Each agent lives in its own file
in this folder and has a config of the same name. A test checks that the two
agree."""

from app.services.agents import provider_check
from app.services.agents.spec import AgentSpec

AGENTS: dict[str, AgentSpec] = {agent.name: agent for agent in [provider_check.AGENT]}


def get_agent(name: str) -> AgentSpec | None:
    return AGENTS.get(name)
