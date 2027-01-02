"""Generates the event catalog in the telemetry doc from the telemetry config.

The doc has text kept in the file and one generated part between two marker lines.
`uv run telemetry-doc` rewrites the generated part; a test fails when it is out
of date.
"""

from app.core.config import (
    FromClient,
    TelemetryConfig,
    TelemetryField,
    TelemetryServerEvent,
    load_config,
)

BEGIN = "<!-- BEGIN GENERATED: uv run telemetry-doc. Do not edit this part. -->"
END = "<!-- END GENERATED -->"


def _names(names: list[str]) -> str:
    return ", ".join(f"`{n}`" for n in names) if names else "none"


def _field(name: str, field: TelemetryField) -> str:
    kind = field.type.value
    if field.values:
        kind += ": " + ", ".join(f"`{v}`" for v in field.values)
    if field.max_length:
        kind += f", at most {field.max_length} characters"
    return f"- `{name}` ({kind}). {field.description}"


def _level(event: TelemetryServerEvent) -> str:
    text = f"`{event.level}`"
    if by := event.level_by:
        text += "".join(
            f", or `{level}` when `{by.field}` is `{value}`"
            for value, level in by.levels.items()
        )
    return text


def _fields(fields: dict[str, TelemetryField]) -> list[str]:
    return [_field(n, f) for n, f in fields.items()] or ["No fields."]


def render_catalog(telemetry: TelemetryConfig) -> str:
    contract = telemetry.contract
    limit = contract.max_string_length
    lines = ["## Rules", ""]
    lines += [f"- {rule}" for rule in contract.rules]

    lines += ["", "## Emitters", ""]
    lines += [f"- `{e.name}`: {e.description}" for e in contract.emitters]

    levels = contract.levels
    lines += ["", "## Levels", "", levels.description, ""]
    lines += [
        f"- `{v.name}` ({v.color}). {v.description}"
        + (" The default." if v.name == levels.default else "")
        for v in levels.levels
    ]

    sent = {
        FromClient.REQUIRED: "a client must send it, not null",
        FromClient.OPTIONAL: "a client may send it, or null",
        FromClient.NEVER: "the service sets it, a client never sends it",
    }
    lines += ["", "## Envelope", ""]
    for f in contract.envelope:
        stored = "may be null" if f.nullable_in_record else "never null"
        lines.append(
            f"- `{f.name}` ({f.type}). {f.description} "
            f"From clients: {sent[f.from_client]}. In the stored record: {stored}."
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

    client = contract.client_events
    lines += [
        "",
        "## Client system fields",
        "",
        telemetry.client_system.description,
        "",
    ]
    lines += _fields(telemetry.client_system.fields)

    lines += [
        "",
        "## Client events",
        "",
        "Each client keeps the closed list of its own screens and events in its "
        "own config. The service checks only the format:",
        "",
        f"- `event`, field names and screen names match `{contract.name_pattern}`.",
        "- The name is not one of the server events below.",
        "- `state_before` and `state_after` are absent or objects with `screen`, "
        "the name of the client's screen.",
        "- `state_before`, `state_after` and `event_data` are flat objects, at most "
        f"{client.max_fields} fields each. A value is a string of at most "
        f"{client.max_string_length} characters, a number or a boolean.",
        "",
        "## Server events",
        "",
        telemetry.server_events.description,
        "",
        f"Strings are at most {limit} characters unless the field says otherwise. "
        "Integers are 0 or more.",
        "",
    ]
    if not telemetry.server_events.events:
        lines += ["None yet.", ""]
    for event in telemetry.server_events.events:
        lines += [f"### `{event.name}`", "", event.description, ""]
        needs = "required" if event.requires_user else "may be null"
        lines.append(f"- `level`: {_level(event)}")
        lines.append(f"- `user_id`: {needs}")
        lines.append("- `event_data`:")
        for name, field in event.fields.items():
            need = "required" if field.required else "optional"
            lines.append(f"  {_field(name, field)} {need.capitalize()}.")
        if not event.fields:
            lines.append("  - No fields.")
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
