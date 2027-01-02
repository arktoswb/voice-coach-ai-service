"""What artifact_updated says changed."""

from typing import Any

import pytest

from app.core.config import AppConfig, ArtifactChangeSummary
from app.services.artifacts.changes import (
    Changes,
    changed_content,
    describe_changes,
)
from app.services.artifacts.document import ArtifactContent, build_document

STEPS = ["Squats", "Plank", "Lunges", "Jumps", "Stretch"]


@pytest.fixture
def summary() -> ArtifactChangeSummary:
    return ArtifactChangeSummary(description="", max_length=200, value_max_length=20)


def _describe(
    config: AppConfig,
    summary: ArtifactChangeSummary,
    before: dict[str, Any],
    after: dict[str, Any],
) -> Changes:
    base: dict[str, Any] = {"title": "Workout", "steps": STEPS}
    documents = [
        build_document(
            config.artifacts, ArtifactContent.model_validate({**base, **content}), True
        ).document
        for content in (before, after)
    ]
    return describe_changes(summary, *documents)


@pytest.mark.parametrize(
    ("before", "after", "parts", "text"),
    [
        ({}, {"title": "Abs"}, ["title"], 'title "Workout" to "Abs"'),
        (
            {"playlist": {"shuffle": True}},
            {"playlist": {"random": True}},
            ["playlist"],
            "shuffle off; random on",
        ),
        (
            {},
            {"steps": ["Jumps", "Squats", "Plank", "Lunges", "Stretch"]},
            ["steps_moved"],
            'moved step 4 "Jumps" to 1',
        ),
        (
            {},
            {"steps": ["Squats", "Lunges", "Jumps", "Stretch", "Plank"]},
            ["steps_moved"],
            'moved step 2 "Plank" to 5',
        ),
        (
            {},
            {"steps": ["Squats", "Side plank", "Lunges", "Jumps", "Stretch"]},
            ["steps_edited"],
            'step 2: text "Plank" to "Side plank"',
        ),
        (  # Long texts show where they differ.
            {"title": "A workout for a long and slow Monday"},
            {"title": "A workout for a long and slow Friday"},
            ["title"],
            'title "...and slow Monday" to "...and slow Friday"',
        ),
        (
            {"steps": ["Plank. 30 seconds"]},
            {"steps": ["Plank. 45 seconds"]},
            ["steps_edited"],
            'step 1 "Plank": seconds 30 to 45',
        ),
        (  # Edited and moved in one save.
            {"steps": ["Squats. 30 seconds", "Plank. 1 minute", "Rest. 1 minute"]},
            {"steps": ["Plank. 1 minute", "Rest. 1 minute", "Squats. 45 seconds"]},
            ["steps_edited"],
            'step 1 "Squats", now step 3: seconds 30 to 45',
        ),
        (  # Only shifted by a step added before it.
            {"steps": ["Plank. 1 minute", "Squats. 30 seconds"]},
            {"steps": ["Rest. 1 minute", "Plank. 1 minute", "Squats. 45 seconds"]},
            ["steps_edited", "steps_added"],
            'step 2 "Squats", now step 3: seconds 30 to 45; added step 1 "Rest"',
        ),
        (
            {"steps": [{"text": "2 + 2?"}]},
            {"steps": [{"text": "2 + 2?", "answer": "4"}]},
            ["steps_edited"],
            'step 1 "2 + 2?": answer none to "4"',
        ),
        (
            {},
            {"steps": [*STEPS, "Rest"]},
            ["steps_added"],
            'added step 6 "Rest"',
        ),
        (
            {},
            {"steps": STEPS[1:]},
            ["steps_removed"],
            'removed step 1 "Squats"',
        ),
        (
            {},
            {"remake_placeholders": ["Longer"]},
            ["remake_placeholders"],
            "remake placeholders changed",
        ),
    ],
)
def test_changes(
    config: AppConfig,
    summary: ArtifactChangeSummary,
    before: dict[str, Any],
    after: dict[str, Any],
    parts: list[str],
    text: str,
) -> None:
    assert _describe(config, summary, before, after) == Changes(parts, text)


@pytest.mark.parametrize(
    ("change", "fields"),
    [
        ({"steps": ["Jumps", "Squats"]}, {"steps"}),
        ({"playlist": {"repeat": True}}, {"playlist"}),
        (
            {"title": "Abs", "steps": ["Plank. 30 seconds"]},
            {"title", "step_kind", "steps"},
        ),
    ],
)
def test_changed_content_redoes_and_undoes_the_change(
    config: AppConfig, change: dict[str, Any], fields: set[str]
) -> None:
    content = {"title": "Workout", "steps": STEPS}
    before, after = (
        build_document(
            config.artifacts, ArtifactContent.model_validate(c), True
        ).document
        for c in (content, {**content, **change})
    )
    old, new = changed_content(before, after)
    assert set(old) == set(new) == fields
    assert {**before.public(), **new} == after.public()
    assert {**after.public(), **old} == before.public()


def test_long_summaries_are_cut(
    config: AppConfig, summary: ArtifactChangeSummary
) -> None:
    steps = [f"Step with quite a long text, number {n}" for n in range(30)]
    found = _describe(config, summary, {}, {"steps": [*STEPS, *steps]})
    assert found.parts == ["steps_added"]
    assert len(found.summary) <= summary.max_length
    assert found.summary.startswith('added step 6 "Step with quite a lo..."; ')
    shown = found.summary.count("added step")
    assert found.summary.endswith(f"; and {30 - shown} more")


def test_the_longest_summary_fits_the_event(config: AppConfig) -> None:
    event = config.telemetry.find_server_event("artifact_updated")
    assert event is not None
    limit = event.fields["changes"].max_length
    assert limit is not None
    assert config.artifacts.change_summary.max_length <= limit
