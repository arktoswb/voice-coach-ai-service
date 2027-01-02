"""The telemetry of artifacts saved by hand, by an agent or by undo, in one
place, since several routers save them."""

from typing import Any

from starlette.requests import Request

from app.core.config import ArtifactChangeSummary
from app.services.artifacts.changes import changed_content, describe_changes
from app.services.artifacts.document import ArtifactDocument
from app.services.artifacts.service import ChangeOrigin, Saved, Undone
from app.services.telemetry.store import emit


def update_data(
    config: ArtifactChangeSummary, before: ArtifactDocument, after: ArtifactDocument
) -> dict[str, Any]:
    """The fields of artifact_updated that say what changed."""
    changes = describe_changes(config, before, after)
    content_before, content_after = changed_content(before, after)
    return {
        "title": after.title,
        "changed": ", ".join(changes.parts),
        "changes": changes.summary,
        "content_before": content_before,
        "content_after": content_after,
        "step_count_before": len(before.steps),
        "step_count_after": len(after.steps),
    }


def emit_saved(
    request: Request,
    user_id: str,
    saved: Saved,
    origin: ChangeOrigin,
    task_id: str | None = None,
) -> None:
    """artifact_created, or artifact_updated if the save changed anything."""
    data: dict[str, Any] = {
        "artifact_id": str(saved.artifact.id),
        "origin": origin.value,
    }
    if task_id is not None:
        data["task_id"] = task_id
    if saved.before is None:
        data |= {"title": saved.document.title, "step_count": len(saved.document.steps)}
        emit(request, "artifact_created", user_id=user_id, event_data=data)
    elif saved.before != saved.document:
        summary = request.app.state.config.artifacts.change_summary
        data |= update_data(summary, saved.before, saved.document)
        emit(request, "artifact_updated", user_id=user_id, event_data=data)


def emit_undone(
    request: Request, user_id: str, artifact_id: int, undone: Undone
) -> None:
    """artifact_updated, or artifact_deleted if undo deleted the artifact."""
    data: dict[str, Any] = {
        "artifact_id": str(artifact_id),
        "origin": "undo",
        "undone_origin": undone.origin.value,
    }
    if undone.task_id is not None:
        data["task_id"] = undone.task_id
    saved = undone.saved
    if saved is None:
        data["title"] = undone.title
        emit(request, "artifact_deleted", user_id=user_id, event_data=data)
    elif saved.before is not None and saved.before != saved.document:
        summary = request.app.state.config.artifacts.change_summary
        data |= update_data(summary, saved.before, saved.document)
        emit(request, "artifact_updated", user_id=user_id, event_data=data)
