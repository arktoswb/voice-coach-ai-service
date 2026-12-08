from fastapi import APIRouter
from pydantic import BaseModel

from app.core.deps import ConfigDep

router = APIRouter()


class ExamplePromptResponse(BaseModel):
    id: str
    title: str
    prompt: str


class ExamplePromptsResponse(BaseModel):
    prompts: list[ExamplePromptResponse]


@router.get("/content/example-prompts")
def example_prompts(config: ConfigDep) -> ExamplePromptsResponse:
    """Example prompts for the create box, one per use case."""
    return ExamplePromptsResponse(
        prompts=[
            ExamplePromptResponse(id=p.id, title=p.title, prompt=p.prompt)
            for p in config.example_prompts.prompts
        ]
    )
