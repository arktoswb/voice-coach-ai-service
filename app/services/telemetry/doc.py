"""Generates the event catalog in the telemetry doc from the telemetry config.

The doc has hand-written text and one generated part between two marker lines.
`uv run telemetry-doc` rewrites the generated part; a test fails when it is out
of date.
"""

from app.core.config import (
    ANY_SCREEN,
    TelemetryConfig,
    TelemetryField,
    TelemetryFields,
    TelemetryState,
    load_config,
)

BEGIN = "<!-- BEGIN GENERATED: uv run telemetry-doc. Do not edit by hand. -->"
END = "<!-- END GENERATED -->"


def _names(names: list[str]) -> str:
    return ", ".join(f"`{n}`" for n in names) if names else "none"


def _part(label: str, part: TelemetryFields | None) -> list[str]:
    if part is None:
        return [f"- {label}: none"]
    lines = [f"- {label}:"]
    screens = part.screens if isinstance(part, TelemetryState) else None
    if screens == ANY_SCREEN:
        lines.append("  - `screen`: any screen")
    elif isinstance(screens, list):
        lines.append(f"  - `screen`: {_names(screens)}")
    if screens:
        lines.append("  - `client_screen`: optional")
    lines.append(f"  - Required: {_names(part.required)}")
    lines.append(f"  - Optional: {_names(part.optional)}")
    return lines


def _field(name: str, field: TelemetryField) -> str:
    kind = field.type.value
    if field.values:
        kind += ": " + ", ".join(f"`{v}`" for v in field.values)
    if field.max_length:
        kind += f", at most {field.max_length} characters"
    return f"- `{name}` ({kind}). {field.description}"


def render_catalog(telemetry: TelemetryConfig) -> str:
    lines = ["## Rules", ""]
    lines += [f"- {rule}" for rule in telemetry.rules]

    lines += ["", "## Emitters", ""]
    lines += [f"- `{e.name}`: {e.description}" for e in telemetry.emitters]

    lines += ["", "## Envelope", ""]
    for f in telemetry.envelope:
        nullable = ", nullable" if f.nullable else ""
        lines.append(
            f"- `{f.name}` ({f.type}{nullable}; from client: {f.from_client}). "
            f"{f.description}"
        )

    headers = telemetry.request_headers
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
        "## Screens",
        "",
        "Logical screens: steps in the product's flow, shared by all clients. "
        "Each client maps its own views to them. Where its views do not line up, "
        "for example two views that both count as one screen, or one view that "
        "shows two screens, the client also sends `client_screen`: its own name "
        "for the view, from its own config. The service checks only that it is a "
        f"string of at most {telemetry.max_string_length} characters.",
        "",
    ]
    lines += [f"- `{name}`: {text}" for name, text in telemetry.screens.items()]

    lines += [
        "",
        "## Fields",
        "",
        f"Strings are at most {telemetry.max_string_length} characters unless "
        "the field says otherwise. Integers are 0 or more.",
        "",
    ]
    lines += [_field(n, f) for n, f in telemetry.fields.items()]

    lines += [
        "",
        "## Client system fields",
        "",
        "Optional keys of `client_system`, next to the required `client`. "
        "Each client's own config picks which of them it collects.",
        "",
    ]
    lines += [_field(n, f) for n, f in telemetry.client_system_fields.items()]

    lines += ["", "## Events", ""]
    for event in telemetry.events:
        lines += [f"### `{event.name}`", "", event.description, ""]
        lines.append(f"- Emitted by: {_names(event.emitted_by)}")
        needs = "required" if event.requires_user else "may be null"
        lines.append(f"- `user_id`: {needs}")
        lines += _part("State before", event.state_before)
        lines += _part("State after", event.state_after)
        lines += _part("Data", event.data)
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
    path = telemetry.doc_path
    path.write_text(
        splice(path.read_text(encoding="utf-8"), render_catalog(telemetry)),
        encoding="utf-8",
    )
    print(f"Updated {path}")
