"""Run a registered agent by name with a JSON input, and print its output.

    uv run python scripts/call_agent/call_agent.py --list
    uv run python scripts/call_agent/call_agent.py provider_check '{"question": "Hi?"}'
    uv run python scripts/call_agent/call_agent.py provider_check \\
        @scripts/call_agent/examples/provider_check.json
    uv run python scripts/call_agent/call_agent.py provider_check \\
        @scripts/call_agent/examples/provider_check.json \\
        --experiment provider_check_effort

The call goes through the agent core like any other: it uses the routes and
experiments configs and is logged in the agent_calls table with source "script".
If the agent has an enabled experiment, its variants run after the control, and
the script waits for them. --experiment runs that experiment instead, even when
it is disabled. Prints the logged control call with its variant calls. Exits 1
when the control call fails, 2 on a bad agent name, experiment or input.
web_tools/call_agent/ does the same from a page.
"""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from app.core.config import AppConfig, load_config
from app.core.database import make_engine, make_session_factory, upgrade
from app.models import AgentCallStatus
from app.services.agents.core import AgentNotFoundError
from app.services.agents.manual_calls import (
    call_and_describe,
    describe_agents,
)
from app.services.agents.providers import Providers, make_providers


def _parse_input(text: str) -> Any:
    """JSON text, or @path to a file of it. Raises ValueError for a file that
    cannot be read or text that is not JSON."""
    if text.startswith("@"):
        path = Path(text[1:])
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as error:
            raise ValueError(f"Cannot read input file {path}: {error}") from error
    return json.loads(text)


def _print(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def main(
    argv: Sequence[str] | None = None,
    config: AppConfig | None = None,
    providers: Providers | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("agent", nargs="?", help="registered agent name")
    parser.add_argument("input", nargs="?", help="JSON input, or @path to a file")
    parser.add_argument("--list", action="store_true", help="list the agents")
    parser.add_argument(
        "--experiment", help="experiment id to run, even when it is disabled"
    )
    parser.add_argument("--user-id", type=int, help="log the call for this user")
    args = parser.parse_args(argv)

    config = config or load_config()
    if args.list:
        _print(describe_agents(config))
        return 0
    if args.agent is None or args.input is None:
        parser.error("give an agent name and a JSON input, or --list")
    engine = make_engine(config.database.resolved_url)
    upgrade(engine)
    try:
        with make_session_factory(engine)() as db:
            described = call_and_describe(
                db,
                config,
                providers if providers is not None else make_providers(config),
                args.agent,
                _parse_input(args.input),
                user_id=args.user_id,
                experiment_id=args.experiment,
            )
    except (AgentNotFoundError, ValidationError, ValueError) as error:
        # json.JSONDecodeError and UnknownUserError are ValueErrors too.
        print(f"Error: {error}", file=sys.stderr)
        return 2
    finally:
        engine.dispose()
    _print(described)
    return 0 if described["status"] == AgentCallStatus.SUCCEEDED else 1


if __name__ == "__main__":
    sys.exit(main())
