"""What a change did to an artifact's content, for telemetry: the parts that
changed as they were and as they are, for replay, and a short text that says
how, for people.

For the text, steps are compared by content, as they have no ids. A step that is
the same but for its place was moved. One that kept its text, or that took the
place of another, was edited. The rest were added or removed. Positions in the
text count from 1, as users see them.
"""

from collections.abc import Callable
from dataclasses import dataclass
from difflib import SequenceMatcher
from os.path import commonprefix
from typing import Any

from app.core.config import ArtifactChangeSummary
from app.services.artifacts.document import (
    ArtifactContent,
    ArtifactDocument,
    Playlist,
    Step,
)


@dataclass(frozen=True)
class Changes:
    # The parts changed, in a fixed order, such as ["title", "steps_moved"].
    parts: list[str]
    # How, such as 'moved step 3 "Plank" to 1'.
    summary: str


@dataclass(frozen=True)
class _StepPairs:
    """Positions of steps, before and after."""

    moved: list[tuple[int, int]]
    edited: list[tuple[int, int]]
    added: list[int]
    removed: list[int]


def _take_pairs(
    removed: list[int], added: list[int], same: Callable[[int, int], bool]
) -> list[tuple[int, int]]:
    """Pairs of a removed and an added step that are the same one, taken out of
    both lists."""
    pairs = []
    for old in list(removed):
        new = next((n for n in added if same(old, n)), None)
        if new is not None:
            pairs.append((old, new))
            removed.remove(old)
            added.remove(new)
    return pairs


def _pair_steps(before: list[Step], after: list[Step]) -> _StepPairs:
    old_keys = [s.model_dump_json() for s in before]
    new_keys = [s.model_dump_json() for s in after]
    blocks = [
        (list(range(i1, i2)), list(range(j1, j2)))
        for tag, i1, i2, j1, j2 in SequenceMatcher(
            None, old_keys, new_keys, autojunk=False
        ).get_opcodes()
        if tag != "equal"
    ]
    removed = [i for old, _ in blocks for i in old]
    added = [j for _, new in blocks for j in new]
    moved = _take_pairs(removed, added, lambda i, j: old_keys[i] == new_keys[j])
    edited = _take_pairs(removed, added, lambda i, j: before[i].text == after[j].text)
    for old, new in blocks:
        old = [i for i in old if i in removed]
        new = [j for j in new if j in added]
        # As many steps as before in this place: each was rewritten.
        if len(old) == len(new):
            edited += zip(old, new, strict=True)
            removed = [i for i in removed if i not in old]
            added = [j for j in added if j not in new]
    return _StepPairs(moved, sorted(edited), added, removed)


class _Writer:
    def __init__(self, config: ArtifactChangeSummary) -> None:
        self._config = config
        self.parts: list[str] = []
        self.lines: list[str] = []

    def add(self, part: str, lines: list[str]) -> None:
        if lines:
            self.parts.append(part)
            self.lines += lines

    def quote(self, text: str, start: int = 0) -> str:
        """text from start, cut to the limit, with dots where it was cut."""
        end = start + self._config.value_max_length
        left = "..." if start else ""
        right = "..." if end < len(text) else ""
        return f'"{left}{text[start:end].strip()}{right}"'

    def from_to(
        self, name: str, before: str | int | None, after: str | int | None
    ) -> str:
        start = 0
        if isinstance(before, str) and isinstance(after, str):
            limit = self._config.value_max_length
            same = len(commonprefix([before, after]))
            # Cut from the left too when the texts differ too far in to show,
            # keeping some of what comes before the difference.
            if max(len(before), len(after)) > limit and same > limit // 2:
                start = same - limit // 2
        shown = [
            "none"
            if value is None
            else self.quote(value, start)
            if isinstance(value, str)
            else str(value)
            for value in (before, after)
        ]
        return f"{name} {shown[0]} to {shown[1]}"

    def summary(self) -> str:
        """The lines that fit, and how many more there are."""
        text = ""
        for index, line in enumerate(self.lines):
            longer = f"{text}; {line}" if text else line
            more = len(self.lines) - index - 1
            rest = f"; and {more} more" if more else ""
            if len(longer) + len(rest) > self._config.max_length:
                cut = f"{text}; and {more + 1} more" if text else line
                return cut[: self._config.max_length]
            text = longer
        return text


def _step_edits(writer: _Writer, before: Step, after: Step) -> str:
    edits = [
        writer.from_to(name, getattr(before, name), getattr(after, name))
        for name in ("text", "seconds", "reps", "answer")
        if getattr(before, name) != getattr(after, name)
    ]
    if before.media != after.media:
        # Named by its kind, image or video.
        if after.media is None:
            edits.append(f"{before.media.kind if before.media else ''} removed")
        else:
            done = "added" if before.media is None else "replaced"
            edits.append(f"{after.media.kind} {done}")
    return ", ".join(edits)


def _switches(before: Playlist, after: Playlist) -> list[str]:
    return [
        f"{name} {'on' if getattr(after, name) else 'off'}"
        for name in Playlist.model_fields
        if getattr(before, name) != getattr(after, name)
    ]


def changed_content(
    before: ArtifactDocument, after: ArtifactDocument
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The content fields that differ, each whole, before and after the change,
    in the document's format. Laid over the document, they undo or redo it."""
    fields = {f for f in ArtifactContent.model_fields if _differ(f, before, after)}
    return (
        before.model_dump(mode="json", include=fields, exclude_none=True),
        after.model_dump(mode="json", include=fields, exclude_none=True),
    )


def _differ(field: str, before: ArtifactDocument, after: ArtifactDocument) -> bool:
    return bool(getattr(before, field) != getattr(after, field))


def describe_changes(
    config: ArtifactChangeSummary, before: ArtifactDocument, after: ArtifactDocument
) -> Changes:
    writer = _Writer(config)
    for name in ("title", "description", "step_kind"):
        old, new = str(getattr(before, name)), str(getattr(after, name))
        if old != new:
            writer.add(name, [writer.from_to(name, old, new)])
    writer.add("playlist", _switches(before.playlist, after.playlist))

    def named(steps: list[Step], index: int) -> str:
        return f"step {index + 1} {writer.quote(steps[index].text)}"

    def edited(old: int, new: int) -> str:
        # A changed text is quoted in the edits, so not here too.
        same_text = before.steps[old].text == after.steps[new].text
        name = named(before.steps, old) if same_text else f"step {old + 1}"
        # Only where it is now: the user may have moved it, or steps added or
        # removed before it may have shifted it.
        return name if old == new else f"{name}, now step {new + 1}"

    pairs = _pair_steps(before.steps, after.steps)
    writer.add(
        "steps_moved",
        [f"moved {named(before.steps, i)} to {j + 1}" for i, j in pairs.moved],
    )
    writer.add(
        "steps_edited",
        [
            f"{edited(i, j)}: {_step_edits(writer, before.steps[i], after.steps[j])}"
            for i, j in pairs.edited
        ],
    )
    writer.add("steps_added", [f"added {named(after.steps, j)}" for j in pairs.added])
    writer.add(
        "steps_removed", [f"removed {named(before.steps, i)}" for i in pairs.removed]
    )
    if before.remake_placeholders != after.remake_placeholders:
        writer.add("remake_placeholders", ["remake placeholders changed"])
    return Changes(writer.parts, writer.summary())
