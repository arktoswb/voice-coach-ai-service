from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict

from app.core.deps import CurrentUserDep, SpeechDep
from app.services.telemetry.store import emit

router = APIRouter()


class SpeechRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    voice_id: str


@router.post("/speech", response_class=Response)
def speak(
    body: SpeechRequest, request: Request, user: CurrentUserDep, speech: SpeechDep
) -> Response:
    """The text spoken in the coach voice, as audio."""
    spoken = speech.speak(body.text, body.voice_id)
    if not spoken.cached:
        emit(
            request,
            "speech_generated",
            user_id=str(user.id),
            event_data={
                "voice_id": body.voice_id,
                "character_count": len(spoken.text),
            },
        )
    return Response(content=spoken.audio, media_type=spoken.content_type)
