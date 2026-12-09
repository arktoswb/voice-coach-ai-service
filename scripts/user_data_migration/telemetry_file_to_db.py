"""Move telemetry events from the old JSON Lines file into the DB.

    uv run python scripts/user_data_migration/telemetry_file_to_db.py FILE

FILE is the old file, data/telemetry.jsonl by default then. Telemetry used to
be stored there, one record per line. It is now the telemetry_events table.
This reads each record of the file, migrates the DB
to the latest schema, and stores the records there, each with its change for
the change feed. Records already stored, by event_id, are skipped, so it can
run twice. The file is left as it is: delete it once the events are in.
"""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from app.core.config import load_config
from app.core.database import make_engine, make_session_factory, upgrade
from app.services.telemetry.events import TelemetryRecord
from app.services.telemetry.store import TelemetryStore


def _record(line: str) -> TelemetryRecord:
    raw = json.loads(line)
    # The file was written before data was renamed event_data.
    if "data" in raw:
        raw["event_data"] = raw.pop("data")
    return TelemetryRecord.model_validate(raw)


def read_file(path: Path) -> list[TelemetryRecord]:
    # Split on newlines only, not splitlines(): JSON keeps characters such as
    # U+2028 unescaped inside strings.
    lines = path.read_text(encoding="utf-8").split("\n")
    return [_record(line) for line in lines if line]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("file", type=Path, help="the old JSON Lines file")
    args = parser.parse_args(argv)
    records = read_file(args.file)
    config = load_config()
    engine = make_engine(config.database.resolved_url)
    upgrade(engine)
    store = TelemetryStore(config, make_session_factory(engine))
    before = len(store.read())
    store.append(records)
    added = len(store.read()) - before
    engine.dispose()
    print(f"Read {len(records)} events, stored {added} new ones.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
