"""The coach artifact document: its models, and the repair that turns what a
client or an agent sends into a document that always plays.

The format is documented in integration_docs/COACH_ARTIFACT_SCHEMA.md, and its
limits and defaults are in the artifacts config. ArtifactContent is what may be
sent; ArtifactDocument is what is stored and answered. build_document() goes
from one to the other and lists every repair it made. It raises ApiError only
when nothing playable is left: an empty title or no usable steps.

Steps are measured one way per artifact, by its step_kind:

- timed: each step has seconds, "Squats. 45 seconds"
- counted: each step has reps, "Jumping jacks. 30 reps"
- unmeasured: text only, "Left hand, yellow"

A step may be sent as text with its amount at the end, which is parsed. With
no step_kind, the kind most steps use is taken, ties going to the first
measured step. A step with no amount gets the default one for the kind; a step
measured the other way is dropped.
"""

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.core.config import ArtifactLimits, ArtifactsConfig
from app.core.errors import ApiError


class StepKind(StrEnum):
    TIMED = "timed"
    COUNTED = "counted"
    UNMEASURED = "unmeasured"


# What is stored and answered.


class _Stored(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Step(_Stored):
    text: str
    # Set for a timed step only.
    seconds: int | None = None
    # Set for a counted step only.
    reps: int | None = None
    # What the coach says at the end of the step, before the next one: the
    # answer to a question the text asks. Optional, for any step kind.
    answer: str | None = None


class Playlist(_Stored):
    # Every step once, in a random order.
    shuffle: bool = False
    # Each next step picked at random, so one can come twice in a row. Stored
    # with shuffle off.
    random: bool = False
    # Start over after the last step.
    repeat: bool = False


class VoiceCommand(_Stored):
    # What the user says. Any of them triggers the command.
    phrases: list[str]
    # What the coach says back.
    reply: str


class ArtifactDocument(_Stored):
    schema_version: int
    title: str
    description: str
    step_kind: StepKind
    steps: list[Step]
    playlist: Playlist
    voice_commands: list[VoiceCommand]
    remake_placeholders: list[str]
    ai_can_read: bool

    def to_json(self) -> str:
        return self.model_dump_json(exclude_none=True)

    def public(self) -> dict[str, Any]:
        """The document as answered: steps without the amounts their kind
        does not use."""
        return self.model_dump(mode="json", exclude_none=True)


# What may be sent. Steps are taken as anything, so a malformed step is
# repaired or dropped instead of failing the request.


class _Sent(BaseModel):
    model_config = ConfigDict(extra="forbid")


class VoiceCommandContent(_Sent):
    phrases: list[str]
    reply: str


class ArtifactContent(_Sent):
    """Everything in a document that the user or an agent writes. Not
    schema_version, set by the service, nor ai_can_read, set only by the user
    through its own endpoint."""

    title: str
    description: str = ""
    step_kind: StepKind | None = None
    steps: list[Any]
    playlist: Playlist = Field(default_factory=Playlist)
    voice_commands: list[VoiceCommandContent] = Field(default_factory=list)
    remake_placeholders: list[str] = Field(default_factory=list)


# What an agent reads and writes: the content in a strict form, every field
# given, so it works as a strict JSON schema for the provider. An agent's
# answer goes through to_content() and build_document() like a client's.


class DraftStep(_Sent):
    text: str
    seconds: int | None
    reps: int | None
    answer: str | None


class DraftPlaylist(_Sent):
    shuffle: bool
    random: bool
    repeat: bool


class ArtifactDraft(_Sent):
    title: str
    description: str
    step_kind: StepKind
    steps: list[DraftStep]
    playlist: DraftPlaylist
    voice_commands: list[VoiceCommandContent]
    remake_placeholders: list[str]

    @classmethod
    def of(cls, document: ArtifactDocument) -> "ArtifactDraft":
        """A stored document as an agent reads it: without schema_version and
        ai_can_read."""
        data = document.model_dump(exclude={"schema_version", "ai_can_read"})
        for step in data["steps"]:
            for key in ("seconds", "reps", "answer"):
                step.setdefault(key, None)
        return cls.model_validate(data)

    def to_content(self) -> ArtifactContent:
        # Only the draft's own fields: an agent's output may add others.
        fields = set(ArtifactDraft.model_fields) - {"steps"}
        return ArtifactContent.model_validate(
            {
                **self.model_dump(include=fields),
                "steps": [s.model_dump(exclude_none=True) for s in self.steps],
            }
        )


class ArtifactRules(_Sent):
    """The limits a document must keep, told to an agent so it writes within
    them. The repair enforces them anyway."""

    limits: ArtifactLimits
    reserved_phrases: list[str]

    @classmethod
    def of(cls, config: ArtifactsConfig) -> "ArtifactRules":
        return cls(
            limits=config.limits,
            reserved_phrases=config.voice_commands.reserved_phrases,
        )


# The repair.

# An amount at the end of a step: "Squats. 45 seconds", "Plank - 1 min",
# "Jumping jacks: 30 reps". Separators before the amount are dropped.
_AMOUNT = (
    r"(?P<amount>\d+(?:\.\d+)?)\s*"
    r"(?P<unit>seconds?|secs?|s|minutes?|mins?|reps?|repetitions?|times)\.?"
)
_WITH_AMOUNT = re.compile(rf"^(?P<text>.*?)[\s.,:;\-]*\s{_AMOUNT}$", re.IGNORECASE)
_AMOUNT_ONLY = re.compile(rf"^{_AMOUNT}$", re.IGNORECASE)
# A list marker a step was written with: "- ", "* ", "1. ", "2) ".
_LIST_MARKER = re.compile(r"^(?:[-*]|\d+[.)])\s+")


@dataclass
class _Parsed:
    text: str
    seconds: int | None = None
    reps: int | None = None
    answer: str | None = None

    @property
    def kind(self) -> StepKind:
        if self.seconds is not None:
            return StepKind.TIMED
        if self.reps is not None:
            return StepKind.COUNTED
        return StepKind.UNMEASURED


@dataclass
class _Repair:
    config: ArtifactsConfig
    repairs: list[str] = field(default_factory=list)

    def note(self, text: str) -> None:
        self.repairs.append(text)

    def line(self, value: str, max_length: int, what: str) -> str:
        """value on one line, spaces trimmed, cut to max_length."""
        text = " ".join(value.split())
        if len(text) > max_length:
            self.note(f"{what} cut to {max_length} characters")
            text = text[:max_length].rstrip()
        return text

    def amount(self, value: Any, unit: str, maximum: int, where: str) -> int | None:
        """A positive whole amount, or None when value is not one."""
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int | float):
            self.note(f"{where}: {unit} {value!r} is not a number; ignored")
            return None
        if value <= 0 or value != value:  # value != value: NaN
            self.note(f"{where}: {unit} {value!r} is not positive; ignored")
            return None
        amount = round(value)
        if amount != value:
            self.note(f"{where}: {unit} {value!r} rounded to {amount}")
        if amount > maximum:
            self.note(f"{where}: {unit} {amount} cut to {maximum}")
            amount = maximum
        return max(amount, 1)

    def parse_text(self, raw: str, where: str) -> _Parsed | None:
        """A step's text, with an amount at its end taken out. None when it
        has no text."""
        limits = self.config.limits
        text = _LIST_MARKER.sub("", " ".join(raw.split()))
        if not text:
            return None
        if _AMOUNT_ONLY.match(text):
            self.note(f"{where}: {text!r} has no text; dropped")
            return None
        parsed = _Parsed(text)
        match = _WITH_AMOUNT.match(text)
        if match is not None and match.group("text").strip(" .,:;-"):
            value = float(match.group("amount"))
            unit = match.group("unit").lower()
            parsed.text = match.group("text").strip(" .,:;-")
            if unit.startswith(("r", "t")):
                parsed.reps = self.amount(value, "reps", limits.step_max_reps, where)
            else:
                seconds = value * 60 if unit.startswith("m") else value
                parsed.seconds = self.amount(
                    seconds, "seconds", limits.step_max_seconds, where
                )
        parsed.text = self.line(
            parsed.text.rstrip(" ."), limits.step_text_max_length, f"{where} text"
        )
        if not parsed.text:
            self.note(f"{where}: {text!r} has no text; dropped")
            return None
        return parsed

    def parse_step(self, raw: Any, where: str) -> _Parsed | None:
        """A step sent as text or as an object with text, seconds, reps and
        answer."""
        limits = self.config.limits
        if isinstance(raw, str):
            return self.parse_text(raw, where)
        if not isinstance(raw, dict):
            self.note(f"{where} is neither text nor an object; dropped")
            return None
        unknown = sorted(set(raw) - {"text", "seconds", "reps", "answer"})
        if unknown:
            self.note(f"{where}: unknown fields {unknown} ignored")
        text = raw.get("text")
        if not isinstance(text, str):
            self.note(f"{where} has no text; dropped")
            return None
        parsed = self.parse_text(text, where)
        if parsed is None:
            if not text.strip():
                self.note(f"{where} has no text; dropped")
            return None
        seconds = self.amount(
            raw.get("seconds"), "seconds", limits.step_max_seconds, where
        )
        reps = self.amount(raw.get("reps"), "reps", limits.step_max_reps, where)
        if seconds is not None or reps is not None:
            parsed.seconds, parsed.reps = seconds, reps
        answer = raw.get("answer")
        if isinstance(answer, str):
            answer = self.line(answer, limits.answer_max_length, f"{where} answer")
            parsed.answer = answer or None
        elif answer is not None:
            self.note(f"{where}: answer {answer!r} is not text; ignored")
        return parsed

    def steps(
        self, raw_steps: list[Any], kind: StepKind | None
    ) -> tuple[StepKind, list[Step]]:
        limits = self.config.limits
        default = self.config.repair
        parsed = [
            step
            for index, raw in enumerate(raw_steps)
            if (step := self.parse_step(raw, f"step {index + 1}")) is not None
        ]
        if kind is None:
            kind = _most_used_kind(parsed)
        steps: list[Step] = []
        for step in parsed:
            where = f"step {step.text!r}"
            if kind is StepKind.UNMEASURED:
                if step.kind is not StepKind.UNMEASURED:
                    self.note(f"{where}: amount dropped, the artifact is unmeasured")
                steps.append(Step(text=step.text, answer=step.answer))
                continue
            amount = step.seconds if kind is StepKind.TIMED else step.reps
            other = step.reps if kind is StepKind.TIMED else step.seconds
            if amount is None and other is not None:
                self.note(f"{where} is not {kind} like the artifact; dropped")
                continue
            if amount is None:
                amount = (
                    default.default_seconds
                    if kind is StepKind.TIMED
                    else default.default_reps
                )
                unit = "seconds" if kind is StepKind.TIMED else "reps"
                self.note(f"{where} had no {unit}; {amount} given")
            if kind is StepKind.TIMED:
                steps.append(Step(text=step.text, seconds=amount, answer=step.answer))
            else:
                steps.append(Step(text=step.text, reps=amount, answer=step.answer))
        if len(steps) > limits.max_steps:
            self.note(f"more than {limits.max_steps} steps; the rest dropped")
            steps = steps[: limits.max_steps]
        return kind, steps

    def voice_commands(self, commands: list[VoiceCommandContent]) -> list[VoiceCommand]:
        limits = self.config.limits
        taken = {_phrase_key(p) for p in self.config.voice_commands.reserved_phrases}
        kept: list[VoiceCommand] = []
        for index, command in enumerate(commands):
            where = f"voice command {index + 1}"
            # A phrase is taken by a command only once the command is kept, so a
            # dropped command or a cut phrase leaves it free for later ones.
            phrases: dict[str, str] = {}
            for raw in command.phrases:
                phrase = " ".join(raw.split())
                key = _phrase_key(phrase)
                if not phrase:
                    continue
                if len(phrase) > limits.phrase_max_length:
                    self.note(f"{where}: phrase {phrase!r} is too long; dropped")
                elif key in taken or key in phrases:
                    self.note(f"{where}: phrase {phrase!r} is taken; dropped")
                else:
                    phrases[key] = phrase
            if len(phrases) > limits.max_phrases_per_command:
                self.note(
                    f"{where}: more than {limits.max_phrases_per_command} phrases"
                )
                phrases = dict(list(phrases.items())[: limits.max_phrases_per_command])
            reply = self.line(command.reply, limits.reply_max_length, f"{where} reply")
            if not phrases or not reply:
                self.note(f"{where} has no usable phrase or reply; dropped")
                continue
            taken.update(phrases)
            kept.append(VoiceCommand(phrases=list(phrases.values()), reply=reply))
        if len(kept) > limits.max_voice_commands:
            self.note(f"more than {limits.max_voice_commands} voice commands")
            kept = kept[: limits.max_voice_commands]
        return kept

    def placeholders(self, raw: list[str]) -> list[str]:
        limits = self.config.limits
        kept: list[str] = []
        for value in raw:
            text = self.line(
                value, limits.remake_placeholder_max_length, "remake placeholder"
            )
            if text and text not in kept:
                kept.append(text)
        if len(kept) > limits.max_remake_placeholders:
            self.note(f"more than {limits.max_remake_placeholders} remake placeholders")
            kept = kept[: limits.max_remake_placeholders]
        return kept


def _phrase_key(phrase: str) -> str:
    return " ".join(phrase.split()).casefold()


def _most_used_kind(steps: list[_Parsed]) -> StepKind:
    """The kind most measured steps use, ties going to the first one;
    unmeasured when none is measured."""
    measured = [s.kind for s in steps if s.kind is not StepKind.UNMEASURED]
    if not measured:
        return StepKind.UNMEASURED
    timed = measured.count(StepKind.TIMED)
    counted = len(measured) - timed
    if timed == counted:
        return measured[0]
    return StepKind.TIMED if timed > counted else StepKind.COUNTED


@dataclass(frozen=True)
class Built:
    document: ArtifactDocument
    # What was changed or dropped, for people. Empty when nothing was.
    repairs: list[str]


def build_document(
    config: ArtifactsConfig, content: ArtifactContent, ai_can_read: bool
) -> Built:
    """The stored document for content, repaired. Raises ApiError when the
    title is empty or no step is usable."""
    repair = _Repair(config)
    limits = config.limits
    title = repair.line(content.title, limits.title_max_length, "title")
    if not title:
        raise ApiError(config.answers.title_invalid)
    description = repair.line(
        content.description, limits.description_max_length, "description"
    )
    kind, steps = repair.steps(content.steps, content.step_kind)
    if not steps:
        raise ApiError(config.answers.no_steps, repairs=repair.repairs)
    playlist = content.playlist
    if playlist.random and playlist.shuffle:
        playlist = playlist.model_copy(update={"shuffle": False})
    document = ArtifactDocument(
        schema_version=config.schema_version,
        title=title,
        description=description,
        step_kind=kind,
        steps=steps,
        playlist=playlist,
        voice_commands=repair.voice_commands(content.voice_commands),
        remake_placeholders=repair.placeholders(content.remake_placeholders),
        ai_can_read=ai_can_read,
    )
    return Built(document, repair.repairs)


def read_document(text: str) -> ArtifactDocument:
    """A stored document."""
    return ArtifactDocument.model_validate_json(text)
