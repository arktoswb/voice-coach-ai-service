"""Draw default reference images with AI, from the prompts in
reference_images.json next to this file.

    uv run python scripts/create_content/reference_images.py cyan_male
    uv run python scripts/create_content/reference_images.py --all
    uv run python scripts/create_content/reference_images.py cyan_male --outfit-only

Each image takes two calls of the OpenAI Images API, with OPENAI_API_KEY from
.env: one draws a new character, one draws it again in its outfit. With
--outfit-only the character in use now stays and only its outfit is drawn
again. The same prompts give a similar character each time, never the same one.

Images go to data/reference_images/, or the folder of --out, and replace what
an earlier run left there. Look at them, then copy the good ones to the folder
of configs/content/reference_images.json. For a new character, add it to that
config and to reference_images.json. Exits 1 when an image fails, 2 on a bad
argument.
"""

import argparse
import base64
import sys
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from string import Template
from typing import Literal

import openai
from pydantic import BaseModel, ConfigDict

from app.core.config import REPO_ROOT, AppConfig, ConfigError, load_config

PROMPTS = Path(__file__).with_suffix(".json")
OUT = REPO_ROOT / "data" / "reference_images"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ThemeStyle(_Model):
    background: str
    style: str


class Character(_Model):
    theme: str
    person: str
    outfit: str


class Prompts(_Model):
    description: str
    model: str
    size: str
    quality: Literal["low", "medium", "high"]
    output_compression: int
    timeout_seconds: float
    max_parallel: int
    character_prompt: str
    outfit_prompt: str
    themes: dict[str, ThemeStyle]
    images: dict[str, Character]


def load_prompts() -> Prompts:
    return Prompts.model_validate_json(PROMPTS.read_text(encoding="utf-8"))


def _image(response: openai.types.ImagesResponse) -> bytes:
    encoded = response.data[0].b64_json if response.data else None
    if not encoded:
        raise ValueError("the answer has no image")
    return base64.b64decode(encoded)


def draw_character(client: openai.OpenAI, prompts: Prompts, image_id: str) -> bytes:
    character = prompts.images[image_id]
    theme = prompts.themes[character.theme]
    return _image(
        client.images.generate(
            model=prompts.model,
            prompt=Template(prompts.character_prompt).substitute(
                person=character.person, background=theme.background, style=theme.style
            ),
            size=prompts.size,
            quality=prompts.quality,
            output_format="webp",
            output_compression=prompts.output_compression,
            timeout=prompts.timeout_seconds,
        )
    )


def draw_outfit(
    client: openai.OpenAI, prompts: Prompts, image_id: str, character: bytes
) -> bytes:
    return _image(
        client.images.edit(
            model=prompts.model,
            image=("character.webp", character, "image/webp"),
            prompt=Template(prompts.outfit_prompt).substitute(
                outfit=prompts.images[image_id].outfit
            ),
            size=prompts.size,
            quality=prompts.quality,
            background="opaque",
            output_format="webp",
            output_compression=prompts.output_compression,
            timeout=prompts.timeout_seconds,
        )
    )


def main(
    argv: Sequence[str] | None = None,
    config: AppConfig | None = None,
    client: openai.OpenAI | None = None,
) -> int:
    config = config or load_config()
    prompts = load_prompts()
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("ids", nargs="*", help=", ".join(prompts.images))
    parser.add_argument("--all", action="store_true", help="every image")
    parser.add_argument("--outfit-only", action="store_true")
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args(argv)
    ids: list[str] = list(prompts.images) if args.all else args.ids
    unknown = sorted(set(ids) - set(prompts.images))
    if unknown or not ids:
        print(f"Unknown ids {unknown}" if unknown else "Name an image, or use --all")
        return 2
    current = {
        i.id: config.reference_images.path(i) for i in config.reference_images.images
    }
    if args.outfit_only and (missing := sorted(set(ids) - set(current))):
        print(f"Not in the reference images config, so not drawn yet: {missing}")
        return 2
    if client is None:
        try:
            client = openai.OpenAI(api_key=config.secrets.require("OPENAI_API_KEY"))
        except ConfigError as error:
            print(error)
            return 2
    args.out.mkdir(parents=True, exist_ok=True)

    def draw(image_id: str) -> bool:
        try:
            character = (
                current[image_id].read_bytes()
                if args.outfit_only
                else draw_character(client, prompts, image_id)
            )
            drawn = draw_outfit(client, prompts, image_id, character)
        except (openai.OpenAIError, ValueError) as error:
            print(f"FAILED  {image_id}: {error}")
            return False
        path = args.out / f"{image_id}.webp"
        path.write_bytes(drawn)
        print(f"ok  {path}")
        return True

    with ThreadPoolExecutor(prompts.max_parallel) as executor:
        return 0 if all(list(executor.map(draw, ids))) else 1


if __name__ == "__main__":
    sys.exit(main())
