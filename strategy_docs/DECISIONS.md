# Decisions

## Local DB: SQLite file

The service uses a SQLite file at `data/voice_coach.db` (`configs/system/database.json`), not Postgres in docker-compose.

- The service runs on one local PC for one person's use. SQLite handles that load.
- Analytics keeps its own DB and reads this service through the HTTP change feed, so no second process needs this DB.
- Install stays one command, with no Docker.
- The DB layer goes through SQLAlchemy, so moving to Postgres is a change of URL plus a driver.
- Tables whose rows are deleted while their ids live on elsewhere, such as artifacts, whose ids are in telemetry and in running tasks, and users, whose ids are also their login tokens, use AUTOINCREMENT, so SQLite never reuses an id, as a Postgres sequence never does.

## Tooling: uv

`uv sync` installs, `uv run serve` runs, the same on macOS, Linux and Windows. uv also installs the Python version in `.python-version`. Spellcheck is codespell so the repo needs no Node.

## Login: a bearer token with no server state

A user is only a name. Registering or logging in answers with a token, which the client sends as `Authorization: Bearer <token>`. The token is the user's id, and the service keeps no login state.

- The service runs on one local PC with no passwords, so anyone may log in as any user. A token cannot protect anything here.
- The bearer token shape is what carries over to a project with real auth. Such projects check a signed token on each request, from a hosted provider or their own JWT, and usually keep no sessions table. Only `token_for()` and `user_for_token()` in `app/services/users/service.py` change; clients and the other endpoints stay the same.
- Deleting a user ends their token, since it names no user any more, and user ids are never reused.
- Logout only records the event. The token keeps working, as a signed token without a revocation list would.

## Migrations: Alembic, run at startup

The app migrates the DB to the latest schema when it starts, so a new install and an update both need only `uv run serve`. The Alembic command line reads its settings from `pyproject.toml` and the DB URL from the database config.

## Agents: routes by effort, A/B tests by config

- An agent declares an effort (low, medium, high) in its config, and `configs/providers/routes.json` names the route for each. A route is picked by name: changing a model is a config edit, and an experiment shows whether it was better.
- Every route spells out the settings of each call: reasoning effort, output token limit and temperature, null when the model does not take one. A route may leave the effort to the model with use_default_effort, and then records the model's documented default in default_effort. An experiment variant can change any of these settings, so effort is tested without a new route. No provider default applies unseen, and each logged call copies the route's model and settings, so the log stays true after the config changes.
- An experiment does not split traffic. Every call of the agent runs the control, the agent as configured, and the caller gets its answer. Then each variant, which changes the route, the prompt or both, runs on the same input and is only logged, linked to the control call. Comparing answers to the same input needs fewer calls than comparing two groups of users, and users never get an untested variant.
- Variants run after the control has finished, one at a time, so they do not compete with it for the provider's rate limits. The service runs them in a background thread so the user does not wait; scripts and the web tool wait to show them. A server stopped mid-run loses the variant calls not yet made.
- The core retries failed provider calls, not the provider SDKs, which send each request once. So each failed attempt is logged at a configured level, retries work the same for every provider, and an agent can override the retry count, timeout and log levels in its own config. A call's latency includes its retries.
- Calls are synchronous and not streamed. Endpoints that run agents start a task the client polls.
- One `agent_calls` row is written per call when it ends, whatever the outcome, with the raw answer even when it does not fit the schema. A crash mid-call leaves no row.
- The provider returns text and the core validates it, so tests with a fake provider check the same path as real calls.

## AI create and remake: in-memory tasks, one agent each

- Creating and remaking are two agents, `create_artifact` and `remake_artifact`, each with its own prompt rules and output schema, so each can be tuned and A/B tested on its own.
- Both write the whole document in a strict form of the artifact schema, then the answer goes through the same repair as content a client sends. No second call to fix an answer: the strict schema leaves little to fix, and an answer with nothing playable fails the task with the repair's own error.
- The agent's limits come from the artifacts config, passed in the agent's input, so the prompt never repeats numbers that could drift and each logged call shows the limits it was given.
- The request builds the agent's input, so the agent sees the artifacts as they were when the user asked, and the requested event can count them. A worker thread runs the agent and saves the answer.
- Tasks live in memory, as a thread pool and a dict. The service runs as one process, and a client already treats a lost task like a failed one, so a table would add a migration and cleanup of tasks a restart cut short, for no gain. A project with several workers moves tasks to the DB or a queue; the endpoints stay the same.
- A remake replaces the artifact in place, or saves a new artifact when the request no longer fits the artifact's purpose. The agent decides, with a flag in its answer, since only it reads the request against the artifact. A new artifact leaves the remade one unchanged.
- A replacing remake is saved only if the content is still what the agent was given. An edit the user saved meanwhile wins, and the task fails with its own code. A change of ai_can_read alone does not block it.
- Undo covers every content change, by hand or by a remake. The artifact keeps a stack in its own `previous_versions` column, one entry per change: who made it, the remake task for AI, and the document it replaced, or null when a remake saved the artifact as new, where undo deletes it. Undo pops the newest, so undoing again steps back one more change. It sits next to the document, written in the same guarded update, so no second table can drift from it, and a change of ai_can_read never lands between them. Unlike tasks, it lives in the DB, because a user may undo long after the task is forgotten. Only the newest entries are kept, as many as the artifacts config says. ai_can_read changes are not undone: they have their own switch. There is no redo.
- At most one remake runs per artifact: asking again answers the running task, so a double tap does not pay for two agent calls.
