"""Generates the event catalog in the telemetry doc from the telemetry config.

The doc has hand-written text and one generated part between two marker lines.
`uv run telemetry-doc` rewrites the generated part; a test fails when it is out
of date.
"""

from app.core.config import (
    TelemetryConfig,
    TelemetryData,
    TelemetryField,
    TelemetryFieldSet,
    TelemetryState,
    load_config,
)

BEGIN = "<!-- BEGIN GENERATED: uv run telemetry-doc. Do not edit by hand. -->"
END = "<!-- END GENERATED -->"


def _names(names: list[str]) -> str:
    return ", ".join(f"`{n}`" for n in names) if names else "none"


def _state(label: str, state: TelemetryState | None) -> list[str]:
    if state is None:
        return [f"- {label}: none"]
    screens = _names(state.screens) if isinstance(state.screens, list) else "any screen"
    return [
        f"- {label}:",
        f"  - `screen`: {screens}",
        f"  - Required screen fields: {_names(state.required)}",
    ]


def _data(data: TelemetryData) -> list[str]:
    return [
        "- Data:",
        f"  - Required: {_names(data.required)}",
        f"  - Optional: {_names(data.optional)}",
    ]


def _field(name: str, field: TelemetryField) -> str:
    kind = field.type.value
    if field.values:
        kind += ": " + ", ".join(f"`{v}`" for v in field.values)
    if field.max_length:
        kind += f", at most {field.max_length} characters"
    return f"- `{name}` ({kind}). {field.description}"


def _fields(field_set: TelemetryFieldSet) -> list[str]:
    if not field_set.fields:
        return ["No fields."]
    return [_field(n, f) for n, f in field_set.fields.items()]


def render_catalog(telemetry: TelemetryConfig) -> str:
    contract = telemetry.contract
    limit = contract.max_string_length
    lines = ["## Rules", ""]
    lines += [f"- {rule}" for rule in contract.rules]

    lines += ["", "## Emitters", ""]
    lines += [f"- `{e.name}`: {e.description}" for e in contract.emitters]

    lines += ["", "## Envelope", ""]
    for f in contract.envelope:
        nullable = ", nullable" if f.nullable else ""
        lines.append(
            f"- `{f.name}` ({f.type}{nullable}; from client: {f.from_client}). "
            f"{f.description}"
        )

    headers = contract.request_headers
    lines += [
        "",
        "## Request headers",
        "",
        "Clients send these on every API call, next to `X-API-Version` and "
        "`X-Client-Version`. Server events take their envelope from them.",
        "",
        f"- `{headers.client_system}`: `client_system`, as JSON",
        f"- `{headers.session_id}`: `session_id`",
        f"- `{headers.time_user}`: `time_user`",
    ]

    lines += [
        "",
        "## Field types",
        "",
        f"Strings are at most {limit} characters unless the field says "
        "otherwise. Integers are 0 or more.",
        "",
        "## Client system fields",
        "",
        telemetry.client_system.description,
        "",
    ]
    lines += _fields(telemetry.client_system)

    lines += [
        "",
        "## Screens",
        "",
        "Logical screens: steps in the product's flow, shared by all clients. "
        "Each client maps its own views to them. Where its views do not line up, "
        "for example two views that both count as one screen, or one view that "
        "shows two screens, the client also sends `client_screen`: its own name "
        "for the view, from its own config. The service checks only that it is a "
        f"string of at most {limit} characters.",
        "",
        "A state holds `screen`, optionally `client_screen`, and any of the "
        "screen's fields below. Each event says which of them it requires.",
    ]
    for name, screen in telemetry.screens.items():
        lines += ["", f"### Screen `{name}`", "", screen.description, ""]
        lines += _fields(screen)

    lines += ["", "## Data fields", "", telemetry.data_fields.description, ""]
    lines += _fields(telemetry.data_fields)

    lines += ["", "## Events", ""]
    for event in telemetry.events.events:
        lines += [f"### `{event.name}`", "", event.description, ""]
        lines.append(f"- Emitted by: {_names(event.emitted_by)}")
        needs = "required" if event.requires_user else "may be null"
        lines.append(f"- `user_id`: {needs}")
        lines += _state("State before", event.state_before)
        lines += _state("State after", event.state_after)
        lines += _data(event.data)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def splice(doc: str, catalog: str) -> str:
    """The doc with its generated part replaced by the catalog."""
    head, begin, rest = doc.partition(BEGIN)
    _, end, tail = rest.partition(END)
    if not begin or not end:
        raise ValueError(f"The telemetry doc must hold the lines {BEGIN} and {END}")
    return f"{head}{BEGIN}\n\n{catalog}\n{END}{tail}"


def main() -> None:
    """Entry point of `uv run telemetry-doc`."""
    telemetry = load_config(env_file=None).telemetry
    path = telemetry.contract.doc_path
    path.write_text(
        splice(path.read_text(encoding="utf-8"), render_catalog(telemetry)),
        encoding="utf-8",
    )
    print(f"Updated {path}")
