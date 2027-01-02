"""The config loader: the only code that reads configs/, .env or the environment.

Every JSON file under configs/ has a typed model here and is registered in
CONFIG_FILES. load_config() reads and validates all of them, plus the secrets
described in configs/secrets.json, and fails with ConfigError on any problem.
The app calls it once at startup; code gets the result from the app (see
app.core.deps), never by reading files itself.
"""

import json
import logging
import re
from datetime import date
from enum import StrEnum
from pathlib import Path
from string import Template
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    SecretStr,
    ValidationError,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIGS_DIR = REPO_ROOT / "configs"
ENV_FILE = REPO_ROOT / ".env"

SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


class ConfigError(Exception):
    """A config file or secret is missing or invalid."""


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class LogLevel(StrEnum):
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"

    @property
    def number(self) -> int:
        """The level as the logging module numbers it."""
        return logging.getLevelNamesMapping()[self.value]


# configs/versions.json


class VersionStatus(StrEnum):
    DEVELOPMENT = "development"
    RELEASED = "released"


def parse_version(text: str) -> tuple[int, int, int] | None:
    match = SEMVER.fullmatch(text)
    if match is None:
        return None
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


class VersionEntry(_Model):
    version: str
    status: VersionStatus
    released_on: date | None
    changes: list[str] = Field(min_length=1)
    compatibility: str

    @model_validator(mode="after")
    def _check(self) -> Self:
        if parse_version(self.version) is None:
            raise ValueError(f"version {self.version!r} is not MAJOR.MINOR.PATCH")
        in_development = self.status is VersionStatus.DEVELOPMENT
        if in_development and self.released_on is not None:
            raise ValueError(f"{self.version}: in development, so no released_on")
        if not in_development and self.released_on is None:
            raise ValueError(f"{self.version}: {self.status} needs released_on")
        return self

    @property
    def number(self) -> tuple[int, int, int]:
        number = parse_version(self.version)
        assert number is not None  # checked by the validator
        return number


class VersionsConfig(_Model):
    rules: list[str]
    versions: list[VersionEntry] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> Self:
        numbers = [v.number for v in self.versions]
        if numbers != sorted(numbers) or len(set(numbers)) != len(numbers):
            raise ValueError("versions must be unique and listed oldest first")
        statuses = [v.status for v in self.versions]
        if VersionStatus.DEVELOPMENT in statuses[:-1]:
            raise ValueError("only the last version can be in development")
        return self

    @property
    def current(self) -> VersionEntry:
        return self.versions[-1]

    def find(self, version: str) -> VersionEntry | None:
        return next((v for v in self.versions if v.version == version), None)

    @property
    def accepted(self) -> list[str]:
        return [v.version for v in self.versions]


# configs/secrets.json


class SecretDescription(_Model):
    name: str
    description: str
    required: bool
    how_to_get: str


class SecretsConfig(_Model):
    description: str
    secrets: list[SecretDescription]


class Secrets(BaseSettings):
    """Secret values. Fields must match configs/secrets.json one to one."""

    model_config = SettingsConfigDict(
        case_sensitive=True, extra="ignore", frozen=True, env_ignore_empty=True
    )

    OPENAI_API_KEY: SecretStr | None = None
    GEMINI_API_KEY: SecretStr | None = None
    GOOGLE_CLOUD_TTS_API_KEY: SecretStr | None = None
    ANALYTICS_API_KEY: SecretStr | None = None

    def require(self, name: str) -> str:
        """The value of a secret, or ConfigError naming it when it is not set."""
        value = getattr(self, name)
        if not isinstance(value, SecretStr):
            raise ConfigError(f"Secret {name} is not set. See configs/secrets.json.")
        return value.get_secret_value()


# configs/system/


class ServerConfig(_Model):
    service_name: str
    title: str
    host: str
    port: int = Field(ge=1, le=65535)
    reload: bool
    log_format: str
    cors_allow_origins: list[str]
    cors_allow_origin_regex: str | None


class DatabaseConfig(_Model):
    description: str
    url: str

    @property
    def resolved_url(self) -> str:
        """The url with a relative sqlite path made absolute from the repo root."""
        prefix = "sqlite:///"
        if self.url.startswith(prefix) and not self.url.startswith(prefix + "/"):
            return prefix + str(REPO_ROOT / self.url[len(prefix) :])
        return self.url


class ErrorAnswer(_Model):
    """How the service answers one kind of failed request."""

    status: int = Field(ge=400, le=599)
    code: str
    message: str


class VersionAnswers(_Model):
    missing: ErrorAnswer
    invalid: ErrorAnswer
    unknown: ErrorAnswer


class VersionCheckConfig(_Model):
    requested_api_version_header: str
    client_version_header: str
    service_api_version_header: str
    exempt_paths: list[str]
    # Paths under these need no version either, such as images that a browser
    # loads on its own.
    exempt_path_prefixes: list[str]
    answers: VersionAnswers


class ApiConfig(_Model):
    version_check: VersionCheckConfig


class WebToolsConfig(_Model):
    description: str
    host: str
    port: int = Field(ge=1, le=65535)


class AnalyticsChangeFeedPage(_Model):
    description: str
    default_size: int = Field(ge=1)
    max_size: int = Field(ge=1)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.default_size > self.max_size:
            raise ValueError("default_size must not be more than max_size")
        return self


class AnalyticsChangeFeedRetention(_Model):
    description: str
    acknowledged_keep_seconds: float = Field(ge=0)
    max_age_days: float = Field(gt=0)
    prune_interval_seconds: float = Field(gt=0)
    expired_log_level: LogLevel


class AnalyticsChangeFeedAnswers(_Model):
    not_configured: ErrorAnswer
    key_invalid: ErrorAnswer
    fell_behind: ErrorAnswer
    sequence_ahead: ErrorAnswer
    page_size_invalid: ErrorAnswer
    entity_unknown: ErrorAnswer
    entity_has_no_user: ErrorAnswer


class AnalyticsChangeFeedEntity(_Model):
    """An entity analytics reads: a table, and the columns analytics gets.
    The entity id, the table's primary key, is always sent apart from them."""

    description: str
    table: str
    fields: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if len(set(self.fields)) != len(self.fields):
            raise ValueError(f"entity of table {self.table}: fields must be unique")
        return self


class AnalyticsChangeFeedTelemetry(_Model):
    """Telemetry events, sent only through the feed, under this entity name."""

    description: str
    entity: str


class AnalyticsChangeFeedConfig(_Model):
    """configs/system/analytics_change_feed.json"""

    description: str
    key_header: str
    key_secret: str
    entities: dict[str, AnalyticsChangeFeedEntity] = Field(min_length=1)
    telemetry: AnalyticsChangeFeedTelemetry
    page: AnalyticsChangeFeedPage
    retention: AnalyticsChangeFeedRetention
    answers: AnalyticsChangeFeedAnswers

    @model_validator(mode="after")
    def _check(self) -> Self:
        tables = [e.table for e in self.entities.values()]
        if len(set(tables)) != len(tables):
            raise ValueError("each table is at most one entity")
        if self.telemetry.entity in self.entities:
            raise ValueError("telemetry.entity must not be the name of an entity")
        return self

    def entity_of_table(self, table: str) -> str | None:
        return next((n for n, e in self.entities.items() if e.table == table), None)


# configs/telemetry/


def _resolve(path: str) -> Path:
    """A path from a config, made absolute from the repo root when relative."""
    resolved = Path(path)
    return resolved if resolved.is_absolute() else REPO_ROOT / resolved


class TelemetryEmitter(_Model):
    name: str
    description: str
    is_client: bool


class FromClient(StrEnum):
    REQUIRED = "required"
    OPTIONAL = "optional"
    NEVER = "never"


class TelemetryLevel(_Model):
    name: str
    color: str
    description: str


class TelemetryLevels(_Model):
    """How much an event matters to a reader, as a log level."""

    description: str
    # The level of an event whose client sent none.
    default: str
    levels: list[TelemetryLevel]

    @model_validator(mode="after")
    def _check(self) -> Self:
        if len(set(self.names)) != len(self.levels):
            raise ValueError("level names must be unique")
        if self.default not in self.names:
            raise ValueError(f"the default level {self.default!r} is not a level")
        return self

    @property
    def names(self) -> list[str]:
        return [level.name for level in self.levels]


class TelemetryEnvelopeField(_Model):
    name: str
    type: str
    # Whether the stored record may hold null. A field the client must send
    # may still be null in a server event, when a request header is missing.
    nullable_in_record: bool
    from_client: FromClient
    description: str


class TelemetryRequestHeaders(_Model):
    client_system: str
    session_id: str
    time_user: str


class TelemetryIngest(_Model):
    max_events_per_request: int = Field(ge=1)
    too_many_events: ErrorAnswer


class TelemetryFieldType(StrEnum):
    STRING = "string"
    INTEGER = "integer"
    BOOLEAN = "boolean"
    ENUM = "enum"
    # A JSON object, whose shape the description tells.
    OBJECT = "object"


class TelemetryField(_Model):
    type: TelemetryFieldType
    values: list[str] | None = None
    max_length: int | None = Field(default=None, ge=1)
    description: str

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.max_length is not None and self.type is not TelemetryFieldType.STRING:
            raise ValueError("only a string field has max_length")
        is_enum = self.type is TelemetryFieldType.ENUM
        if is_enum and not self.values:
            raise ValueError("an enum field needs values")
        if not is_enum and self.values is not None:
            raise ValueError("only an enum field has values")
        return self


class TelemetryFieldSet(_Model):
    """A described set of typed fields."""

    description: str
    fields: dict[str, TelemetryField]


class TelemetryClientEvents(_Model):
    """Limits on the format of client events, whose names and fields the
    service does not know."""

    max_fields: int = Field(ge=1)
    max_string_length: int = Field(ge=1)


class TelemetryContract(_Model):
    """configs/telemetry/contract.json"""

    description: str
    rules: list[str]
    name_pattern: str
    max_string_length: int = Field(ge=1)
    client_events: TelemetryClientEvents
    emitters: list[TelemetryEmitter]
    levels: TelemetryLevels
    envelope: list[TelemetryEnvelopeField]
    request_headers: TelemetryRequestHeaders
    ingest: TelemetryIngest
    doc_file: str

    @model_validator(mode="after")
    def _check(self) -> Self:
        if sum(not e.is_client for e in self.emitters) != 1:
            raise ValueError("exactly one emitter is the server (is_client false)")
        if not any(e.is_client for e in self.emitters):
            raise ValueError("at least one emitter is a client (is_client true)")
        return self

    @property
    def server_emitter(self) -> str:
        return next(e.name for e in self.emitters if not e.is_client)

    @property
    def client_emitters(self) -> list[str]:
        """Names of the emitters that are clients, the values of
        client_system.client."""
        return [e.name for e in self.emitters if e.is_client]

    @property
    def doc_path(self) -> Path:
        return _resolve(self.doc_file)


class TelemetryEventField(TelemetryField):
    """A field of one server event's event_data."""

    required: bool


class TelemetryLevelBy(_Model):
    """Another level for some values of one enum field."""

    field: str
    levels: dict[str, str]


class TelemetryServerEvent(_Model):
    name: str
    description: str
    level: str
    level_by: TelemetryLevelBy | None = None
    requires_user: bool
    fields: dict[str, TelemetryEventField]

    @model_validator(mode="after")
    def _check_level_by(self) -> Self:
        if self.level_by is None:
            return self
        field = self.fields.get(self.level_by.field)
        unknown = set(self.level_by.levels) - set((field and field.values) or [])
        if unknown:
            raise ValueError(
                f"{self.name}: level_by needs an enum field with the values "
                f"{sorted(unknown)}"
            )
        return self

    def level_of(self, event_data: dict[str, Any]) -> str:
        """The level of one event of this name."""
        if self.level_by is None:
            return self.level
        value = event_data.get(self.level_by.field)
        return self.level_by.levels.get(str(value), self.level)


class TelemetryServerEvents(_Model):
    """configs/telemetry/server_events.json"""

    description: str
    events: list[TelemetryServerEvent]


class TelemetryConfig(_Model):
    """configs/telemetry/: one model over the folder's files."""

    contract: TelemetryContract
    client_system: TelemetryFieldSet
    server_events: TelemetryServerEvents

    @model_validator(mode="after")
    def _check(self) -> Self:
        if "client" in self.client_system.fields:
            raise ValueError("'client' is reserved for the client of client_system")
        pattern = re.compile(self.contract.name_pattern)
        server = self.server_events
        names = [e.name for e in server.events]
        if len(set(names)) != len(names):
            raise ValueError("server event names must be unique")
        field_names = [f for e in server.events for f in e.fields]
        for name in [*names, *field_names]:
            if not pattern.fullmatch(name):
                raise ValueError(f"{name!r} does not match name_pattern")
        for event in server.events:
            by = event.level_by.levels.values() if event.level_by else ()
            unknown = {event.level, *by} - set(self.contract.levels.names)
            if unknown:
                raise ValueError(f"{event.name}: unknown level {sorted(unknown)}")
        return self

    def find_server_event(self, name: str) -> TelemetryServerEvent | None:
        return next((e for e in self.server_events.events if e.name == name), None)


# configs/services/


class UserNameConfig(_Model):
    description: str
    min_length: int = Field(ge=1)
    max_length: int = Field(ge=1)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.min_length > self.max_length:
            raise ValueError("min_length must not be more than max_length")
        return self


class UserSettingsConfig(_Model):
    themes: list[str] = Field(min_length=1)
    default_theme: str

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.default_theme not in self.themes:
            raise ValueError("default_theme must be one of themes")
        return self


class UserAnswers(_Model):
    name_invalid: ErrorAnswer
    name_taken: ErrorAnswer
    user_not_found: ErrorAnswer
    not_logged_in: ErrorAnswer
    theme_unknown: ErrorAnswer
    voice_unknown: ErrorAnswer


class UsersConfig(_Model):
    """configs/services/users.json"""

    description: str
    name: UserNameConfig
    settings: UserSettingsConfig
    answers: UserAnswers


class ArtifactLimits(_Model):
    title_max_length: int = Field(ge=1)
    description_max_length: int = Field(ge=1)
    max_steps: int = Field(ge=1)
    step_text_max_length: int = Field(ge=1)
    answer_max_length: int = Field(ge=1)
    step_max_seconds: int = Field(ge=1)
    step_max_reps: int = Field(ge=1)
    max_remake_placeholders: int = Field(ge=0)
    remake_placeholder_max_length: int = Field(ge=1)


class ArtifactRepair(_Model):
    description: str
    default_seconds: int = Field(ge=1)
    default_reps: int = Field(ge=1)


class ArtifactUndo(_Model):
    description: str
    # Content changes kept per artifact to undo, newest first.
    steps: int = Field(ge=0)


class ArtifactChangeSummary(_Model):
    """How artifact_updated tells what changed."""

    description: str
    # Longest summary, and longest text quoted in it, in characters.
    max_length: int = Field(ge=1)
    value_max_length: int = Field(ge=1)


class ArtifactAnswers(_Model):
    not_found: ErrorAnswer
    nothing_to_undo: ErrorAnswer
    title_invalid: ErrorAnswer
    no_steps: ErrorAnswer
    write_conflict: ErrorAnswer


class ArtifactsConfig(_Model):
    """configs/services/artifacts.json"""

    description: str
    schema_version: int = Field(ge=1)
    ai_can_read_default: bool
    undo: ArtifactUndo
    change_summary: ArtifactChangeSummary
    limits: ArtifactLimits
    repair: ArtifactRepair
    answers: ArtifactAnswers

    @model_validator(mode="after")
    def _check(self) -> Self:
        limits = self.limits
        if self.repair.default_seconds > limits.step_max_seconds:
            raise ValueError("repair.default_seconds is over limits.step_max_seconds")
        if self.repair.default_reps > limits.step_max_reps:
            raise ValueError("repair.default_reps is over limits.step_max_reps")
        return self


class ArtifactTaskUserRequest(_Model):
    description: str
    max_length: int = Field(ge=1)
    max_length_reached_log_level: LogLevel


class ArtifactTaskContext(_Model):
    description: str
    max_artifacts: int = Field(ge=0)
    max_artifacts_reached_log_level: LogLevel


class ArtifactTaskRunning(_Model):
    description: str
    max_parallel_tasks: int = Field(ge=1)
    reached_max_parallel_tasks_log_level: LogLevel


class ArtifactTaskFinished(_Model):
    description: str
    keep_seconds: float = Field(ge=0)
    failure_log_level: LogLevel


class ClientPolling(_Model):
    description: str
    interval_seconds: float = Field(gt=0)
    give_up_after_seconds: float = Field(gt=0)


class ArtifactTaskAnswers(_Model):
    prompt_invalid: ErrorAnswer
    task_not_found: ErrorAnswer
    agent_failed: ErrorAnswer
    changed_while_remaking: ErrorAnswer
    task_crashed: ErrorAnswer


class ArtifactTasksConfig(_Model):
    """configs/services/artifact_tasks.json"""

    description: str
    user_request: ArtifactTaskUserRequest
    context: ArtifactTaskContext
    running: ArtifactTaskRunning
    finished: ArtifactTaskFinished
    client_polling: ClientPolling
    answers: ArtifactTaskAnswers


class StepMediaReferences(_Model):
    description: str
    max_listed: int = Field(ge=1)


class StepMediaUnused(_Model):
    description: str
    keep_days: float = Field(ge=0)


class StepMediaServing(_Model):
    description: str
    cache_control: str


class StepMediaAnswers(_Model):
    not_found: ErrorAnswer
    step_not_found: ErrorAnswer
    reference_not_found: ErrorAnswer
    task_not_found: ErrorAnswer
    agent_failed: ErrorAnswer
    step_changed: ErrorAnswer
    task_crashed: ErrorAnswer


class StepMediaConfig(_Model):
    """configs/services/step_media.json"""

    description: str
    references: StepMediaReferences
    running: ArtifactTaskRunning
    finished: ArtifactTaskFinished
    client_polling: ClientPolling
    unused: StepMediaUnused
    serving: StepMediaServing
    answers: StepMediaAnswers


class SessionLogAnswers(_Model):
    not_found: ErrorAnswer
    text_invalid: ErrorAnswer


class SessionLogConfig(_Model):
    """configs/services/session_log.json"""

    description: str
    text_max_length: int = Field(ge=1)
    answers: SessionLogAnswers


class FeatureRequestLimits(_Model):
    message_max_length: int = Field(ge=1)


class ContactMessageLimits(_Model):
    message_max_length: int = Field(ge=1)
    name_max_length: int = Field(ge=1)
    email_max_length: int = Field(ge=1)


class FeedbackAnswers(_Model):
    message_invalid: ErrorAnswer
    field_too_long: ErrorAnswer


class FeedbackConfig(_Model):
    """configs/services/feedback.json"""

    description: str
    feature_request: FeatureRequestLimits
    contact_message: ContactMessageLimits
    answers: FeedbackAnswers


class SpeechText(_Model):
    description: str
    max_length: int = Field(ge=1)


class SpeechProvider(_Model):
    description: str
    url: str
    api_key_secret: str
    language_code: str
    # A str.format() pattern with {language_code} and {voice_id}.
    voice_name_format: str
    audio_encoding: str
    audio_content_type: str
    # Null sends none: the voice's normal rate.
    speaking_rate: float | None = Field(gt=0)
    timeout_seconds: float = Field(gt=0)
    failure_log_level: LogLevel

    @model_validator(mode="after")
    def _check(self) -> Self:
        try:
            self.voice_name("x")
        except (KeyError, IndexError, ValueError) as error:
            raise ValueError(
                "voice_name_format takes only {language_code} and {voice_id}"
            ) from error
        return self

    def voice_name(self, voice_id: str) -> str:
        """The provider's name of a voice from the voice catalog."""
        return self.voice_name_format.format(
            language_code=self.language_code, voice_id=voice_id
        )


class SpeechCacheConfig(_Model):
    description: str
    enabled: bool
    folder: str
    max_megabytes: float = Field(gt=0)
    # A read or write of the cache that failed, as on a full disk.
    failure_log_level: LogLevel

    @property
    def path(self) -> Path:
        return _resolve(self.folder)

    @property
    def max_bytes(self) -> int:
        return int(self.max_megabytes * 1024 * 1024)


class SpeechAnswers(_Model):
    text_invalid: ErrorAnswer
    voice_unknown: ErrorAnswer
    unavailable: ErrorAnswer
    provider_failed: ErrorAnswer


class SpeechConfig(_Model):
    """configs/services/speech.json"""

    description: str
    text: SpeechText
    provider: SpeechProvider
    cache: SpeechCacheConfig
    answers: SpeechAnswers


# configs/content/


class ExamplePrompt(_Model):
    id: str
    title: str
    prompt: str = Field(min_length=1)


class ExamplePromptsConfig(_Model):
    """configs/content/example_prompts.json"""

    description: str
    prompts: list[ExamplePrompt] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> Self:
        ids = [p.id for p in self.prompts]
        if len(set(ids)) != len(ids):
            raise ValueError("example prompt ids must be unique")
        return self


class CoachVoice(_Model):
    id: str
    # What the voice picker shows. Left out when it is the id.
    name: str | None = Field(default=None, min_length=1)

    @property
    def display_name(self) -> str:
        return self.name or self.id


class CoachVoicesConfig(_Model):
    """configs/content/coach_voices.json"""

    description: str
    default: str
    voices: list[CoachVoice] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if len(set(self.ids)) != len(self.ids):
            raise ValueError("voice ids must be unique")
        if self.default not in self.ids:
            raise ValueError("default must be one of the voices")
        return self

    @property
    def ids(self) -> list[str]:
        return [v.id for v in self.voices]


# configs/providers/


class ReferenceImage(_Model):
    id: str = Field(pattern=r"^[a-z0-9_]+$")
    theme: str
    # Shown to people under the image.
    name: str
    file: str


class ReferenceImagesConfig(_Model):
    """configs/content/reference_images.json"""

    description: str
    folder: str
    content_type: str
    images: list[ReferenceImage] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> Self:
        ids = [i.id for i in self.images]
        if len(set(ids)) != len(ids):
            raise ValueError("reference image ids must be unique")
        missing = [i.file for i in self.images if not self.path(i).is_file()]
        if missing:
            raise ValueError(f"no such files in {self.folder}: {missing}")
        return self

    def path(self, image: ReferenceImage) -> Path:
        return _resolve(self.folder) / image.file

    def find(self, image_id: str) -> ReferenceImage | None:
        return next((i for i in self.images if i.id == image_id), None)

    def for_theme(self, theme: str) -> list[ReferenceImage]:
        """Every image, those of the theme first, otherwise as listed."""
        return sorted(self.images, key=lambda i: i.theme != theme)


class Effort(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class ProviderInfo(_Model):
    description: str
    implemented: bool
    api_key_secret: str | None
    # Where calls go, for a provider called without its own client library.
    url: str | None = None


class Route(_Model):
    """A provider, a model and the settings sent with every call. None of the
    settings has a default: each route in the config spells them out."""

    provider: str
    model: str
    # True: no reasoning effort is sent, so the model uses its own default.
    use_default_effort: bool
    # The model's own default effort, as the provider documents it: what a
    # call gets with use_default_effort. Not sent. Null when the provider's
    # docs do not say, or the model has no reasoning effort.
    default_effort: str | None
    # The effort sent. Null exactly when use_default_effort is true.
    reasoning_effort: str | None
    max_output_tokens: int = Field(ge=1)
    temperature: float | None = Field(ge=0)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.use_default_effort and self.reasoning_effort is not None:
            raise ValueError("use_default_effort sends no reasoning_effort: set null")
        if not self.use_default_effort and self.reasoning_effort is None:
            raise ValueError("set reasoning_effort, or use_default_effort true")
        return self

    @property
    def settings(self) -> dict[str, Any]:
        """Every field but provider and model: the settings of each call. A
        null value is kept, meaning the setting is not sent."""
        return self.model_dump(exclude={"provider", "model"})

    def with_settings(self, overrides: "RouteSettingsOverrides") -> "Route":
        """The route with an experiment variant's settings. Raises ValueError
        when the result is not a valid route."""
        changed = overrides.model_dump(exclude_unset=True)
        return Route.model_validate({**self.model_dump(), **changed})


class RouteSettingsOverrides(_Model):
    """Route settings an experiment variant changes. A field left out keeps
    the route's value; null is a value, such as reasoning_effort null with
    use_default_effort true."""

    use_default_effort: bool | None = None
    reasoning_effort: str | None = None
    max_output_tokens: int | None = Field(default=None, ge=1)
    temperature: float | None = Field(default=None, ge=0)


class MediaKind(StrEnum):
    """What a step can show."""

    IMAGE = "image"
    VIDEO = "video"


class ImageRoute(_Model):
    """A provider, a model and the settings sent with every call of an agent
    that draws images. None of the settings has a default."""

    provider: str
    model: str
    kind: Literal[MediaKind.IMAGE]
    size: str = Field(pattern=r"^(auto|[1-9]\d*x[1-9]\d*)$")
    quality: str
    background: str
    output_compression: int | None = Field(ge=0, le=100)

    @property
    def settings(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude={"provider", "model"})


class VideoRoute(_Model):
    """The same for an agent that draws videos, with how its clip is
    made, by services/media/video.py."""

    provider: str
    model: str
    kind: Literal[MediaKind.VIDEO]
    resolution: str
    aspect_ratio: str
    # The length to draw, before clip_speed.
    seconds: int = Field(ge=1)
    # The side of the square clip in pixels, even for H.264, and its H.264
    # quality: lower is better and larger.
    clip_size: int = Field(ge=16, multiple_of=2)
    clip_crf: int = Field(ge=0, le=51)
    # How many times faster than drawn a clip plays.
    clip_speed: float = Field(gt=0, le=4)
    # What stands still at the start and the end is cut, but for
    # still_frames at each. Still is what moves less than still_motion, a part
    # of what moves between two frames where the video moves much.
    still_motion: float = Field(ge=0, lt=1)
    still_frames: int = Field(ge=0)
    # How far a color may be from the background's, in its most different
    # channel of 0 to 255, to become the one background color. Up to
    # background_same it does, from background_other on it stays, and between
    # them the two are mixed.
    background_same: int = Field(ge=0, le=255)
    background_other: int = Field(ge=0, le=255)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.background_same >= self.background_other:
            raise ValueError("background_same must be less than background_other")
        return self

    @property
    def settings(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude={"provider", "model"})


class CallSettings(_Model):
    """How the core makes one agent call: retries, timeouts and log levels."""

    # Attempts after the first, for failures the provider marks retryable:
    # timeouts, lost connections, rate limits and server errors.
    max_retries: int = Field(ge=0)
    timeout_per_retry_seconds: float = Field(gt=0)
    # The wait before the first retry, doubled before each later one.
    retry_delay_seconds: float = Field(ge=0)
    # A failed attempt that will be retried.
    failure_per_retry_log_level: LogLevel
    # A call that failed for good: out of retries, a failure that is not
    # retried, or output that does not fit the schema.
    failure_per_call_log_level: LogLevel

    def with_overrides(self, overrides: "CallSettingsOverrides") -> "CallSettings":
        changed = overrides.model_dump(exclude_none=True)
        return self.model_validate({**self.model_dump(), **changed})


class CallSettingsOverrides(_Model):
    """An agent's own call settings. A missing or null field keeps the default
    from the routes config."""

    max_retries: int | None = Field(default=None, ge=0)
    timeout_per_retry_seconds: float | None = Field(default=None, gt=0)
    retry_delay_seconds: float | None = Field(default=None, ge=0)
    failure_per_retry_log_level: LogLevel | None = None
    failure_per_call_log_level: LogLevel | None = None


class RoutesConfig(_Model):
    """configs/providers/routes.json"""

    description: str
    rules: list[str]
    # The defaults for every agent. An agent's config can override them.
    calls: CallSettings
    providers: dict[str, ProviderInfo]
    routes: dict[str, Route]
    by_effort: dict[Effort, str]
    # For agents that draw, which name one in image_route.
    image_routes: dict[
        str, Annotated[ImageRoute | VideoRoute, Field(discriminator="kind")]
    ]

    @model_validator(mode="after")
    def _check(self) -> Self:
        for name, route in self.routes.items():
            if route.provider not in self.providers:
                raise ValueError(f"route {name}: unknown provider {route.provider}")
        if set(self.by_effort) != set(Effort):
            raise ValueError("by_effort needs a route for each effort")
        for route_name in self.by_effort.values():
            self.usable_route(route_name)
        both = set(self.routes) & set(self.image_routes)
        if both:
            raise ValueError(f"routes and image_routes share names {sorted(both)}")
        for name in self.image_routes:
            self.usable_image_route(name)
        return self

    def usable_image_route(self, name: str) -> ImageRoute | VideoRoute:
        """The image route, or ValueError when it is unknown or its provider
        is a placeholder or unknown."""
        route = self.image_routes.get(name)
        if route is None:
            raise ValueError(f"unknown image route {name}")
        provider = self.providers.get(route.provider)
        if provider is None or not provider.implemented:
            raise ValueError(f"image route {name}: unusable provider {route.provider}")
        return route

    def usable_route(self, name: str) -> Route:
        """The route, or ValueError when it is unknown or a placeholder."""
        route = self.routes.get(name)
        if route is None:
            raise ValueError(f"unknown route {name}")
        if not self.providers[route.provider].implemented:
            raise ValueError(f"route {name} uses placeholder provider {route.provider}")
        return route


# The variant name logged for the control call: the agent as configured.
CONTROL_VARIANT = "control"


class Variant(_Model):
    """Runs after the control on the same input, changing the route, its
    settings, the prompt, or any of them."""

    id: str
    description: str
    route: str | None
    # Changes to the settings of the variant's route, or of the control's.
    settings: RouteSettingsOverrides
    prompt_variant: str | None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.id == CONTROL_VARIANT:
            raise ValueError(f"variant id {CONTROL_VARIANT!r} is reserved")
        unchanged = not self.settings.model_fields_set
        if self.route is None and self.prompt_variant is None and unchanged:
            raise ValueError(f"variant {self.id} changes nothing: same as control")
        return self


class Experiment(_Model):
    id: str
    description: str
    agent: str
    enabled: bool
    variants: list[Variant] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> Self:
        ids = [v.id for v in self.variants]
        if len(set(ids)) != len(ids):
            raise ValueError(f"experiment {self.id}: variant ids must be unique")
        return self


class ExperimentsConfig(_Model):
    """configs/providers/experiments.json"""

    description: str
    rules: list[str]
    experiments: list[Experiment]

    @model_validator(mode="after")
    def _check(self) -> Self:
        ids = [e.id for e in self.experiments]
        if len(set(ids)) != len(ids):
            raise ValueError("experiment ids must be unique")
        enabled = [e.agent for e in self.experiments if e.enabled]
        if len(set(enabled)) != len(enabled):
            raise ValueError("at most one enabled experiment per agent")
        return self

    def enabled_for(self, agent: str) -> Experiment | None:
        return next(
            (e for e in self.experiments if e.enabled and e.agent == agent), None
        )

    def find(self, experiment_id: str) -> Experiment | None:
        return next((e for e in self.experiments if e.id == experiment_id), None)


class ProvidersConfig(_Model):
    """configs/providers/: one model over the folder's files."""

    routes: RoutesConfig
    experiments: ExperimentsConfig

    @model_validator(mode="after")
    def _check(self) -> Self:
        for experiment in self.experiments.experiments:
            for variant in experiment.variants:
                if variant.route is not None:
                    try:
                        if variant.route in self.routes.image_routes:
                            self.routes.usable_image_route(variant.route)
                        else:
                            self.routes.usable_route(variant.route)
                    except ValueError as error:
                        raise ValueError(
                            f"experiment {experiment.id}, variant {variant.id}: {error}"
                        ) from error
        return self


# configs/agents/

AGENT_NAME = re.compile(r"^[a-z][a-z0-9_]*$")


class PromptText(Template):
    """A prompt template. ${field} is an input field; ${field.key} is a key
    inside it, at any depth, such as ${rules.limits.max_steps}."""

    idpattern = r"(?a:[_a-z][_a-z0-9]*(?:\.[_a-z][_a-z0-9]*)*)"


def _valid_template(text: str) -> str:
    # get_identifiers() skips what it cannot parse, and substitute() raises
    # on it when the agent runs: refuse it when the config loads.
    if not PromptText(text).is_valid():
        raise ValueError(
            "invalid placeholder: write ${field} or ${field.key} for an input "
            "field and $$ for a literal dollar sign"
        )
    return text


# A prompt: ${field} is replaced by the agent's input field of that name,
# ${field.key} by a key inside it, and ${input_json} by the whole input. $$ is
# a literal dollar sign.
PromptTemplate = Annotated[str, AfterValidator(_valid_template)]


class PromptVariant(_Model):
    """Replaces the agent's prompts in an experiment variant. A null prompt
    keeps the agent's own. An empty system prompt sends no instructions; a
    user prompt cannot be empty."""

    description: str
    system_prompt: PromptTemplate | None
    user_prompt: PromptTemplate | None = Field(min_length=1)


class AgentConfig(_Model):
    """One agent's config. The prompts are templates: ${field} is replaced by
    the input field of that name, ${field.key} by a key inside it,
    ${input_json} by the whole input, and $$ by a literal dollar sign. An empty
    system prompt sends no instructions; the user prompt cannot be empty."""

    description: str
    # An agent that writes names an effort, which picks its route. One that
    # draws names an image route instead.
    effort: Effort | None = None
    image_route: str | None = None
    system_prompt: PromptTemplate
    user_prompt: PromptTemplate = Field(min_length=1)
    prompt_variants: dict[str, PromptVariant]
    calls: CallSettingsOverrides

    @model_validator(mode="after")
    def _check(self) -> Self:
        if (self.effort is None) == (self.image_route is None):
            raise ValueError("an agent has either an effort or an image_route")
        return self

    def route_name(self, routes: RoutesConfig) -> str:
        """The name of the agent's own route, in routes or image_routes."""
        if self.image_route is not None:
            return self.image_route
        assert self.effort is not None  # _check
        return routes.by_effort[self.effort]


class AgentsConfig(RootModel[dict[str, AgentConfig]]):
    """configs/agents/: each file is one agent, named after the file."""

    model_config = ConfigDict(frozen=True)

    @model_validator(mode="after")
    def _check(self) -> Self:
        for name in self.root:
            if not AGENT_NAME.fullmatch(name):
                raise ValueError(f"agent name {name!r} is not snake_case")
        return self

    def get(self, name: str) -> AgentConfig | None:
        return self.root.get(name)


# The whole config


class AppConfig(_Model):
    versions: VersionsConfig
    secrets_info: SecretsConfig
    server: ServerConfig
    database: DatabaseConfig
    api: ApiConfig
    web_tools: WebToolsConfig
    analytics_change_feed: AnalyticsChangeFeedConfig
    telemetry: TelemetryConfig
    users: UsersConfig
    artifacts: ArtifactsConfig
    artifact_tasks: ArtifactTasksConfig
    step_media: StepMediaConfig
    session_log: SessionLogConfig
    feedback: FeedbackConfig
    speech: SpeechConfig
    coach_voices: CoachVoicesConfig
    example_prompts: ExamplePromptsConfig
    reference_images: ReferenceImagesConfig
    providers: ProvidersConfig
    agents: AgentsConfig
    secrets: Secrets

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.speech.provider.api_key_secret not in Secrets.model_fields:
            raise ValueError(
                f"speech: unknown secret {self.speech.provider.api_key_secret}"
            )
        feed_secret = self.analytics_change_feed.key_secret
        if feed_secret not in Secrets.model_fields:
            raise ValueError(f"analytics_change_feed: unknown secret {feed_secret}")
        for name, provider in self.providers.routes.providers.items():
            secret = provider.api_key_secret
            if secret is not None and secret not in Secrets.model_fields:
                raise ValueError(f"provider {name}: unknown secret {secret}")
        themes = self.users.settings.themes
        if {i.theme for i in self.reference_images.images} != set(themes):
            raise ValueError(
                "reference_images: needs images for exactly the themes of the "
                f"users config, {themes}"
            )
        routes = self.providers.routes
        for agent_name, agent_config in self.agents.root.items():
            if agent_config.image_route is not None:
                try:
                    routes.usable_image_route(agent_config.image_route)
                except ValueError as error:
                    raise ValueError(f"agent {agent_name}: {error}") from error
        for experiment in self.providers.experiments.experiments:
            agent = self.agents.get(experiment.agent)
            if agent is None:
                raise ValueError(
                    f"experiment {experiment.id}: unknown agent {experiment.agent}"
                )
            for variant in experiment.variants:
                where = f"experiment {experiment.id}, variant {variant.id}"
                prompt = variant.prompt_variant
                if prompt is not None and prompt not in agent.prompt_variants:
                    raise ValueError(
                        f"{where}: agent {experiment.agent} has no prompt variant "
                        f"{prompt}"
                    )
                route_name = variant.route or agent.route_name(routes)
                if agent.image_route is not None:
                    own = routes.image_routes[agent.image_route]
                    other = routes.image_routes.get(route_name)
                    if other is None or other.kind is not own.kind:
                        raise ValueError(f"{where}: needs an image route of its kind")
                    if variant.settings.model_fields_set:
                        raise ValueError(
                            f"{where}: an image route takes no settings; name "
                            "another image route"
                        )
                    continue
                if route_name in routes.image_routes:
                    raise ValueError(f"{where}: {route_name} is an image route")
                route = routes.routes[route_name]
                try:
                    route.with_settings(variant.settings)
                except ValidationError as error:
                    raise ValueError(
                        f"{where}: settings make an invalid route: {error}"
                    ) from error
        return self


# AppConfig field -> (file or folder under configs/, its model). Every JSON file
# there must be listed, or be inside a listed folder. A folder, written with a
# trailing slash, is read as one object: each JSON file is a key named after the
# file, and each subfolder a key holding an object of its files.
CONFIG_FILES: dict[str, tuple[str, type[BaseModel]]] = {
    "versions": ("versions.json", VersionsConfig),
    "secrets_info": ("secrets.json", SecretsConfig),
    "server": ("system/server.json", ServerConfig),
    "database": ("system/database.json", DatabaseConfig),
    "api": ("system/api.json", ApiConfig),
    "web_tools": ("system/web_tools.json", WebToolsConfig),
    "analytics_change_feed": (
        "system/analytics_change_feed.json",
        AnalyticsChangeFeedConfig,
    ),
    "telemetry": ("telemetry/", TelemetryConfig),
    "users": ("services/users.json", UsersConfig),
    "artifacts": ("services/artifacts.json", ArtifactsConfig),
    "artifact_tasks": ("services/artifact_tasks.json", ArtifactTasksConfig),
    "step_media": ("services/step_media.json", StepMediaConfig),
    "session_log": ("services/session_log.json", SessionLogConfig),
    "feedback": ("services/feedback.json", FeedbackConfig),
    "speech": ("services/speech.json", SpeechConfig),
    "coach_voices": ("content/coach_voices.json", CoachVoicesConfig),
    "example_prompts": ("content/example_prompts.json", ExamplePromptsConfig),
    "reference_images": ("content/reference_images.json", ReferenceImagesConfig),
    "providers": ("providers/", ProvidersConfig),
    "agents": ("agents/", AgentsConfig),
}


# A JSON value written as {"$file": "name.md"} is the text of that file,
# relative to the JSON file's folder, for text too long to read in JSON, such
# as prompts. One newline at the end of the file is dropped. A list of names,
# such as {"$file": ["agent.md", "shared.md"]}, is their texts in that order,
# joined with a blank line, so agents can share part of a prompt.
FILE_REFERENCE = "$file"


def _include_files(value: Any, folder: Path, root: Path, used: set[Path]) -> Any:
    """value with every file reference replaced by the file's text. Adds each
    file read to used."""
    if isinstance(value, list):
        return [_include_files(v, folder, root, used) for v in value]
    if not isinstance(value, dict):
        return value
    if set(value) != {FILE_REFERENCE}:
        return {k: _include_files(v, folder, root, used) for k, v in value.items()}
    names = value[FILE_REFERENCE]
    if not isinstance(names, list):
        names = [names]
    if not names:
        raise ConfigError(f"{FILE_REFERENCE} in {folder} names no file")
    return "\n\n".join(_include_file(str(name), folder, root, used) for name in names)


def _include_file(name: str, folder: Path, root: Path, used: set[Path]) -> str:
    path = (folder / name).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ConfigError(f"{FILE_REFERENCE} {name!r} in {folder} is outside configs/")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise ConfigError(f"{FILE_REFERENCE} {name!r} in {folder}: {error}") from error
    used.add(path)
    return text.removesuffix("\n")


def _read_json(path: Path, root: Path, used: set[Path]) -> Any:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise ConfigError(f"Missing config file {path}") from error
    except json.JSONDecodeError as error:
        raise ConfigError(f"{path} is not valid JSON: {error}") from error
    return _include_files(data, path.parent, root, used)


def _read(path: Path, root: Path, used: set[Path]) -> Any:
    """A JSON file, or a folder of them read as one object, with the files it
    references included."""
    if not path.is_dir():
        return _read_json(path, root, used)
    return {
        child.stem if child.is_file() else child.name: _read(child, root, used)
        for child in sorted(path.iterdir())
        if child.is_dir() or child.suffix == ".json"
    }


def _load_secrets(info: SecretsConfig, env_file: Path | None) -> Secrets:
    described = {s.name for s in info.secrets}
    modeled = set(Secrets.model_fields)
    if described != modeled:
        raise ConfigError(
            "configs/secrets.json and the Secrets model disagree: "
            f"only in secrets.json {sorted(described - modeled)}, "
            f"only in the model {sorted(modeled - described)}"
        )
    secrets = Secrets(_env_file=env_file)
    missing = [
        s.name for s in info.secrets if s.required and getattr(secrets, s.name) is None
    ]
    if missing:
        raise ConfigError(f"Required secrets are not set: {', '.join(missing)}")
    return secrets


def load_config(
    configs_dir: Path = CONFIGS_DIR, env_file: Path | None = ENV_FILE
) -> AppConfig:
    """Read and validate every config. Raises ConfigError on any problem."""
    on_disk = {
        p.relative_to(configs_dir).as_posix() for p in configs_dir.rglob("*.json")
    }
    registered = [name for name, _ in CONFIG_FILES.values()]
    unregistered = {
        path
        for path in on_disk
        if path not in registered
        and not any(n.endswith("/") and path.startswith(n) for n in registered)
    }
    if unregistered:
        raise ConfigError(
            "Config files without a model in app/core/config.py: "
            f"{sorted(unregistered)}"
        )
    sections: dict[str, Any] = {}
    used: set[Path] = set()
    for field, (name, model) in CONFIG_FILES.items():
        try:
            data = _read(configs_dir / name, configs_dir, used)
            sections[field] = model.model_validate(data)
        except ValidationError as error:
            raise ConfigError(f"configs/{name} is invalid:\n{error}") from error
    unused = {
        p.relative_to(configs_dir).as_posix()
        for p in configs_dir.rglob("*")
        # Hidden files, such as .DS_Store, are the system's.
        if p.is_file()
        and not p.name.startswith(".")
        and p.suffix != ".json"
        and p.resolve() not in used
    }
    if unused:
        raise ConfigError(
            f"Files in configs/ that no config references with {FILE_REFERENCE}: "
            f"{sorted(unused)}"
        )
    secrets = _load_secrets(sections["secrets_info"], env_file)
    try:
        return AppConfig(**sections, secrets=secrets)
    except ValidationError as error:
        raise ConfigError(f"configs/ disagree with each other:\n{error}") from error
