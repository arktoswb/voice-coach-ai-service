"""The config loader: the only code that reads configs/, .env or the environment.

Every JSON file under configs/ has a typed model here and is registered in
CONFIG_FILES. load_config() reads and validates all of them, plus the secrets
described in configs/secrets.json, and fails with ConfigError on any problem.
The app calls it once at startup; code gets the result from the app (see
app.core.deps), never by reading files itself.
"""

import json
import re
from datetime import date
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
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


# configs/versions.json


class VersionStatus(StrEnum):
    DEVELOPMENT = "development"
    RELEASED = "released"


def parse_version(text: str) -> tuple[int, int, int] | None:
    match = SEMVER.match(text)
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


class VersionAnswer(_Model):
    status: int = Field(ge=400, le=599)
    code: str
    message: str


class VersionAnswers(_Model):
    missing: VersionAnswer
    invalid: VersionAnswer
    unknown: VersionAnswer


class VersionCheckConfig(_Model):
    requested_api_version_header: str
    client_version_header: str
    service_api_version_header: str
    exempt_paths: list[str]
    answers: VersionAnswers


class ApiConfig(_Model):
    version_check: VersionCheckConfig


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


class TelemetryEnvelopeField(_Model):
    name: str
    type: str
    nullable: bool
    from_client: FromClient
    description: str


class TelemetryRequestHeaders(_Model):
    client_system: str
    session_id: str
    time_user: str


class TelemetryIngest(_Model):
    max_events_per_request: int = Field(ge=1)
    store_file: str
    too_many_events: VersionAnswer

    @property
    def store_path(self) -> Path:
        return _resolve(self.store_file)


class TelemetryFieldType(StrEnum):
    STRING = "string"
    INTEGER = "integer"
    BOOLEAN = "boolean"
    ENUM = "enum"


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
    """A described set of typed fields: a screen, the data fields, the client
    system fields."""

    description: str
    fields: dict[str, TelemetryField]


class TelemetryContract(_Model):
    """configs/telemetry/contract.json"""

    description: str
    rules: list[str]
    event_name_pattern: str
    max_string_length: int = Field(ge=1)
    emitters: list[TelemetryEmitter]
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


# Keys every state may hold next to its screen's fields.
STATE_KEYS = ("screen", "client_screen")


class TelemetryState(_Model):
    """State before or after an event: the screens it may be on and the screen
    fields it must hold. It may also hold any other field of its screen."""

    # A list of screen names, or "any" for any screen.
    screens: list[str] | Literal["any"]
    required: list[str]


class TelemetryData(_Model):
    """An event's data: which data fields must be sent, which may be."""

    required: list[str]
    optional: list[str]

    @property
    def names(self) -> list[str]:
        return [*self.required, *self.optional]


class TelemetryEventSpec(_Model):
    name: str
    description: str
    emitted_by: list[str] = Field(min_length=1)
    requires_user: bool
    state_before: TelemetryState | None
    state_after: TelemetryState | None
    data: TelemetryData

    @property
    def states(self) -> dict[str, TelemetryState | None]:
        return {"state_before": self.state_before, "state_after": self.state_after}


class TelemetryEvents(_Model):
    """configs/telemetry/events.json"""

    description: str
    events: list[TelemetryEventSpec]


class TelemetryConfig(_Model):
    """configs/telemetry/: one model over the folder's files."""

    contract: TelemetryContract
    client_system: TelemetryFieldSet
    screens: dict[str, TelemetryFieldSet]
    data_fields: TelemetryFieldSet
    events: TelemetryEvents

    def screen_names(self, state: TelemetryState) -> list[str]:
        if isinstance(state.screens, list):
            return state.screens
        return list(self.screens)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if "client" in self.client_system.fields:
            raise ValueError("'client' is reserved for the client of client_system")
        for name, screen in self.screens.items():
            if reserved := set(STATE_KEYS) & set(screen.fields):
                raise ValueError(f"screen {name}: {sorted(reserved)} are reserved")
        contract = self.contract
        pattern = re.compile(contract.event_name_pattern)
        names = [e.name for e in self.events.events]
        if len(set(names)) != len(names):
            raise ValueError("event names must be unique")
        emitters = {e.name for e in contract.emitters}
        for event in self.events.events:
            where = f"event {event.name}"
            if not pattern.match(event.name):
                raise ValueError(f"{where}: name does not match event_name_pattern")
            if unknown := set(event.emitted_by) - emitters:
                raise ValueError(f"{where}: unknown emitters {sorted(unknown)}")
            data = event.data
            if set(data.required) & set(data.optional):
                raise ValueError(f"{where}: data lists a field twice")
            if unknown := set(data.names) - set(self.data_fields.fields):
                raise ValueError(f"{where}: data uses unknown fields {sorted(unknown)}")
            for label, state in event.states.items():
                if state is None:
                    continue
                if contract.server_emitter in event.emitted_by:
                    raise ValueError(f"{where}: the server has no screen, so no state")
                if isinstance(state.screens, list) and (
                    unknown := set(state.screens) - set(self.screens)
                ):
                    raise ValueError(f"{where}: {label} uses unknown screens {unknown}")
                for screen_name in self.screen_names(state):
                    have = self.screens[screen_name].fields
                    if missing := set(state.required) - set(have):
                        raise ValueError(
                            f"{where}: {label} requires {sorted(missing)}, "
                            f"which screen {screen_name} does not have"
                        )
        return self

    def find(self, name: str) -> TelemetryEventSpec | None:
        return next((e for e in self.events.events if e.name == name), None)


# The whole config


class AppConfig(_Model):
    versions: VersionsConfig
    secrets_info: SecretsConfig
    server: ServerConfig
    database: DatabaseConfig
    api: ApiConfig
    telemetry: TelemetryConfig
    secrets: Secrets


# AppConfig field -> (file or folder under configs/, its model). Every JSON file
# there must be listed, or be inside a listed folder. A folder, written with a
# trailing slash, is read as one object: each JSON file is a key named after the
# file, and each subfolder a key holding an object of its files.
CONFIG_FILES: dict[str, tuple[str, type[_Model]]] = {
    "versions": ("versions.json", VersionsConfig),
    "secrets_info": ("secrets.json", SecretsConfig),
    "server": ("system/server.json", ServerConfig),
    "database": ("system/database.json", DatabaseConfig),
    "api": ("system/api.json", ApiConfig),
    "telemetry": ("telemetry/", TelemetryConfig),
}


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise ConfigError(f"Missing config file {path}") from error
    except json.JSONDecodeError as error:
        raise ConfigError(f"{path} is not valid JSON: {error}") from error


def _read(path: Path) -> Any:
    """A JSON file, or a folder of them read as one object."""
    if not path.is_dir():
        return _read_json(path)
    return {
        child.stem if child.is_file() else child.name: _read(child)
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
    for field, (name, model) in CONFIG_FILES.items():
        try:
            sections[field] = model.model_validate(_read(configs_dir / name))
        except ValidationError as error:
            raise ConfigError(f"configs/{name} is invalid:\n{error}") from error
    secrets = _load_secrets(sections["secrets_info"], env_file)
    return AppConfig(**sections, secrets=secrets)
