import json
import re
from pathlib import Path
from typing import Any

import pytest

from app.core.config import (
    CONFIG_FILES,
    REPO_ROOT,
    AppConfig,
    ConfigError,
    load_config,
)


def _edit(path: Path, change: Any) -> None:
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))


def test_repo_configs_load(config: AppConfig) -> None:
    assert config.versions.current.version
    assert config.server.port > 0


def test_unregistered_config_file_fails(configs_copy: Path) -> None:
    (configs_copy / "system" / "stray.json").write_text("{}")
    with pytest.raises(ConfigError, match="stray.json"):
        load_config(configs_copy, env_file=None)


def test_unknown_field_fails(configs_copy: Path) -> None:
    _edit(configs_copy / "system" / "server.json", lambda d: d.update(extra=1))
    with pytest.raises(ConfigError, match="server.json"):
        load_config(configs_copy, env_file=None)


def test_invalid_json_fails(configs_copy: Path) -> None:
    (configs_copy / "system" / "api.json").write_text("{")
    with pytest.raises(ConfigError, match="not valid JSON"):
        load_config(configs_copy, env_file=None)


def _version(version: str, status: str) -> dict[str, Any]:
    return {
        "version": version,
        "status": status,
        "released_on": None if status == "development" else "2026-01-01",
        "changes": ["x"],
        "compatibility": "x",
    }


@pytest.mark.parametrize(
    "versions",
    [
        [_version("0.2.0", "released"), _version("0.1.0", "released")],
        [_version("0.1.0", "development"), _version("0.2.0", "development")],
        [_version("0.1.0", "released"), _version("0.2.0", "retired")],
        [_version("1.0", "development")],
        [{**_version("0.1.0", "released"), "released_on": None}],
    ],
    ids=["order", "two-dev", "unknown-status", "not-semver", "no-date"],
)
def test_versions_rules_enforced(
    configs_copy: Path, versions: list[dict[str, Any]]
) -> None:
    _edit(configs_copy / "versions.json", lambda d: d.update(versions=versions))
    with pytest.raises(ConfigError, match="versions.json"):
        load_config(configs_copy, env_file=None)


def test_secret_described_but_not_modeled_fails(configs_copy: Path) -> None:
    def add(data: dict[str, Any]) -> None:
        data["secrets"].append(
            {"name": "NEW_KEY", "description": "", "required": False, "how_to_get": ""}
        )

    _edit(configs_copy / "secrets.json", add)
    with pytest.raises(ConfigError, match="NEW_KEY"):
        load_config(configs_copy, env_file=None)


def test_required_secret_missing_fails(
    configs_copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    def require(data: dict[str, Any]) -> None:
        data["secrets"][0]["required"] = True

    _edit(configs_copy / "secrets.json", require)
    with pytest.raises(ConfigError, match="OPENAI_API_KEY"):
        load_config(configs_copy, env_file=None)


def test_secrets_read_from_env_file(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("ANALYTICS_API_KEY=abc\n")
    config = load_config(env_file=env_file)
    assert config.secrets.require("ANALYTICS_API_KEY") == "abc"


def test_missing_secret_error_names_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GOOGLE_CLOUD_TTS_API_KEY", raising=False)
    clean = load_config(env_file=None)
    with pytest.raises(ConfigError, match="GOOGLE_CLOUD_TTS_API_KEY"):
        clean.secrets.require("GOOGLE_CLOUD_TTS_API_KEY")


def test_env_example_lists_every_secret(config: AppConfig) -> None:
    example = (REPO_ROOT / ".env.example").read_text()
    names = set(re.findall(r"^([A-Z0-9_]+)=", example, re.MULTILINE))
    assert names == {s.name for s in config.secrets_info.secrets}


def test_only_the_loader_reads_configs_and_environment() -> None:
    loader = REPO_ROOT / "app" / "core" / "config.py"
    forbidden = re.compile(r"os\.environ|os\.getenv|json\.load\b|\bconfigs/|\.env\b")
    offenders = [
        str(path.relative_to(REPO_ROOT))
        for path in (REPO_ROOT / "app").rglob("*.py")
        if path != loader and forbidden.search(path.read_text())
    ]
    assert offenders == []


def test_registry_covers_every_section() -> None:
    sections = set(AppConfig.model_fields) - {"secrets"}
    assert sections == set(CONFIG_FILES)


# Text files referenced with $file


def _set_description(configs: Path, value: Any) -> None:
    _edit(
        configs / "agents" / "provider_check.json",
        lambda d: d.update(description=value),
    )


def test_a_file_reference_is_the_files_text(configs_copy: Path) -> None:
    (configs_copy / "agents" / "notes.md").write_text("Line one.\n\nLine two.\n")
    _set_description(configs_copy, {"$file": "notes.md"})
    agent = load_config(configs_copy, env_file=None).agents.root["provider_check"]
    assert agent.description == "Line one.\n\nLine two."


def test_agent_prompts_are_read_from_their_files(config: AppConfig) -> None:
    folder = REPO_ROOT / "configs" / "agents"
    for name in ("create_artifact", "remake_artifact"):
        agent = config.agents.root[name]
        parts = [f"{name}.system.md", "create_or_remake_artifact_common.system.md"]
        texts = [(folder / part).read_text().removesuffix("\n") for part in parts]
        assert agent.system_prompt == "\n\n".join(texts)


def test_a_list_of_file_references_joins_the_files(configs_copy: Path) -> None:
    (configs_copy / "agents" / "one.md").write_text("Part one.\n")
    (configs_copy / "agents" / "two.md").write_text("Part two.\n")
    _set_description(configs_copy, {"$file": ["one.md", "two.md"]})
    agent = load_config(configs_copy, env_file=None).agents.root["provider_check"]
    assert agent.description == "Part one.\n\nPart two."


@pytest.mark.parametrize(
    "reference",
    ["missing.md", "../../pyproject.toml"],
    ids=["missing", "outside-configs"],
)
def test_a_bad_file_reference_fails(configs_copy: Path, reference: str) -> None:
    _set_description(configs_copy, {"$file": reference})
    with pytest.raises(ConfigError, match=re.escape(reference)):
        load_config(configs_copy, env_file=None)


def test_a_file_no_config_references_fails(configs_copy: Path) -> None:
    (configs_copy / "agents" / "forgotten.md").write_text("Old prompt")
    with pytest.raises(ConfigError, match="forgotten.md"):
        load_config(configs_copy, env_file=None)


def test_hidden_files_are_ignored(configs_copy: Path) -> None:
    (configs_copy / "agents" / ".DS_Store").write_bytes(b"\x00")
    load_config(configs_copy, env_file=None)
