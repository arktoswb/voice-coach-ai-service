import logging
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from app.core.deps import ConfigDep, TelemetryStoreDep
from app.services.telemetry.events import ClientEvent, record_from_client

router = APIRouter()
logger = logging.getLogger(__name__)


class IngestRequest(BaseModel):
    # Entries are checked one by one in ingest(), so one malformed entry
    # rejects only itself, not the whole batch.
    events: list[Any]


class RejectedEvent(BaseModel):
    index: int
    event_id: str | None
    errors: list[str]


class IngestResponse(BaseModel):
    accepted: list[str]
    rejected: list[RejectedEvent]


def _validation_errors(error: ValidationError) -> list[str]:
    return [
        f"{'.'.join(str(p) for p in e['loc']) or 'event'}: {e['msg']}"
        for e in error.errors()
    ]


@router.post(
    "/telemetry/events",
    response_model=IngestResponse,
    responses={422: {"model": IngestResponse}},
)
def ingest(
    body: IngestRequest,
    request: Request,
    response: Response,
    config: ConfigDep,
    store: TelemetryStoreDep,
) -> IngestResponse | JSONResponse:
    """Store the events that match the telemetry config and reject the rest.
    Answers 200 when all were accepted, 422 when any was rejected."""
    telemetry = config.telemetry
    ingest_config = telemetry.contract.ingest
    if len(body.events) > ingest_config.max_events_per_request:
        answer = ingest_config.too_many_events
        return JSONResponse(
            status_code=answer.status,
            content={
                "error": {
                    "code": answer.code,
                    "message": answer.message,
                    "max_events_per_request": ingest_config.max_events_per_request,
                }
            },
        )
    records = []
    rejected = []
    for index, raw in enumerate(body.events):
        raw_id = raw.get("event_id") if isinstance(raw, dict) else None
        event_id = raw_id if isinstance(raw_id, str) else None
        try:
            event = ClientEvent.model_validate(raw)
        except ValidationError as error:
            rejected.append(
                RejectedEvent(
                    index=index, event_id=event_id, errors=_validation_errors(error)
                )
            )
            continue
        record, errors = record_from_client(telemetry, event, request)
        if record is None:
            rejected.append(
                RejectedEvent(index=index, event_id=event_id, errors=errors)
            )
        else:
            records.append(record)
    store.append(records)
    for item in rejected:
        raw = body.events[item.index]
        name = raw.get("event") if isinstance(raw, dict) else None
        # ERROR, so a log shipping tool reports each rejection as an issue: a
        # rejected event is a bug in the client or in the telemetry config.
        logger.error(
            "Rejected telemetry event %r (index %d, event_id %s) from client "
            "version %r, API version %r: %s",
            name,
            item.index,
            item.event_id,
            request.state.client_version,
            request.state.api_version,
            "; ".join(item.errors),
            extra={"telemetry_event": name, "telemetry_errors": item.errors},
        )
    if rejected:
        response.status_code = 422
    return IngestResponse(
        accepted=[str(r.event_id) for r in records], rejected=rejected
    )
