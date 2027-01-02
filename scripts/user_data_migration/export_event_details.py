"""Write what the server events of 0.2.0 tell and older stored ones left out.

    uv run python scripts/user_data_migration/export_event_details.py FILE

Since 0.2.0 artifact_updated says what changed, artifact events have the title,
and Session Log events the text. Only analytics keeps events, and only this DB
still knows those details of old ones, so this writes them to FILE, as JSON, for
scripts/user_data_migration/update_server_events.py in the analytics repo:

- artifact_changes: by artifact id, oldest first, the changes kept to undo, with
  the event_data fields of artifact_updated. Images agents drew on steps are
  left out, as step_media_finished tells them.
- remakes: by agent call id, the same fields for each remake in the agent call
  log, also of artifacts deleted since.
- artifact_titles and session_log_texts: by id, as they are now.

FILE holds what users wrote: delete it when done. This only reads the DB. It
stops when the change feed still holds old events: let analytics read them first.
"""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import AppConfig, load_config
from app.core.database import make_engine, make_session_factory
from app.models import AgentCall, Artifact, SessionLog
from app.models.agent_call import AgentCallStatus
from app.services.agents import remake_artifact
from app.services.artifacts.document import (
    ArtifactDocument,
    ArtifactDraft,
    build_document,
)
from app.services.artifacts.events import update_data
from app.services.artifacts.service import ChangeOrigin, document_of, versions_of
from app.services.telemetry.events import check_event
from app.services.telemetry.store import TelemetryStore


def old_events_in_feed(config: AppConfig, store: TelemetryStore) -> int:
    """Server events analytics has not read that no longer match the config."""
    server = config.telemetry.contract.server_emitter
    return sum(
        bool(
            check_event(
                config.telemetry,
                event=r.event,
                emitter=r.emitter,
                user_id=r.user_id,
                state_before=r.state_before,
                state_after=r.state_after,
                event_data=r.event_data,
            )
        )
        for r in store.read()
        if r.emitter == server
    )


def _artifact_changes(config: AppConfig, artifact: Artifact) -> list[dict[str, Any]]:
    """The changes of previous_versions, each from the document it replaced to
    the next one."""
    versions = versions_of(artifact)
    # The document of an entry is null when a remake saved the artifact as new.
    documents = [
        ArtifactDocument.model_validate(v["document"]) if v["document"] else None
        for v in versions
    ]
    documents.append(document_of(artifact))
    changes = []
    for version, old, new in zip(versions, documents, documents[1:], strict=False):
        if old is None or new is None:
            continue
        origin = ChangeOrigin(version["origin"])
        # The AI permission is not content: its changes have their own event.
        new = new.model_copy(update={"ai_can_read": old.ai_can_read})
        if origin is ChangeOrigin.AI and old.without_media() == new.without_media():
            continue
        changes.append(
            {
                "origin": origin.value,
                "task_id": version["task_id"],
                **update_data(config.artifacts.change_summary, old, new),
            }
        )
    return changes


def _remakes(db: Session, config: AppConfig) -> dict[str, dict[str, Any]]:
    agent = remake_artifact.AGENT
    query = select(AgentCall).where(
        AgentCall.agent == agent.name,
        AgentCall.status == AgentCallStatus.SUCCEEDED.value,
    )
    remakes = {}
    for call in db.scalars(query):
        output = remake_artifact.RemakeArtifactOutput.model_validate_json(
            call.output or ""
        )
        if output.new_artifact:
            continue
        draft = ArtifactDraft.model_validate(json.loads(call.input)["artifact"])
        before = build_document(config.artifacts, draft.to_content(), True).document
        after = build_document(
            config.artifacts, output.to_content(), True, before=before
        ).document
        remakes[str(call.id)] = update_data(
            config.artifacts.change_summary, before, after
        )
    return remakes


def export(db: Session, config: AppConfig) -> dict[str, Any]:
    artifacts = list(db.scalars(select(Artifact)))
    return {
        "artifact_changes": {
            str(a.id): _artifact_changes(config, a) for a in artifacts
        },
        "remakes": _remakes(db, config),
        "artifact_titles": {str(a.id): document_of(a).title for a in artifacts},
        "session_log_texts": {
            str(entry.id): entry.text for entry in db.scalars(select(SessionLog))
        },
    }


def main(argv: Sequence[str] | None = None, config: AppConfig | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("file", type=Path, help="the JSON file to write")
    args = parser.parse_args(argv)
    config = config or load_config()
    engine = make_engine(config.database.resolved_url)
    factory = make_session_factory(engine)
    try:
        waiting = old_events_in_feed(config, TelemetryStore(config, factory))
        if waiting:
            print(
                f"The change feed still holds {waiting} old events. Let analytics "
                "read them, then run this again."
            )
            return 1
        with factory() as db:
            found = export(db, config)
    finally:
        engine.dispose()
    args.file.write_text(json.dumps(found, indent=2, ensure_ascii=False), "utf-8")
    print(
        f"Wrote {sum(map(len, found['artifact_changes'].values()))} artifact changes, "
        f"{len(found['remakes'])} remakes and {len(found['session_log_texts'])} "
        f"Session Log texts to {args.file}."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
