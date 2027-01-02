"""Move telemetry events from the old JSON Lines file into the change feed.

    uv run python scripts/user_data_migration/telemetry_file_to_db.py FILE

FILE is the old file, data/telemetry.jsonl by default then. Telemetry used to
be stored there, one record per line. Events now go to analytics through the
change feed only. This reads each record of the file, migrates the DB to the
latest schema, and puts the records in the feed. Running it twice puts them in
twice, under the same event_ids, and analytics stores each once. The file is
left as it is: delete it once analytics has read the events.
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


def _record(line: str, default_level: str) -> TelemetryRecord:
    # The file was written before events had a level.
    raw = {"level": default_level, **json.loads(line)}
    # The file was written before data was renamed event_data.
    if "data" in raw:
        raw["event_data"] = raw.pop("data")
    return TelemetryRecord.model_validate(raw)


def read_file(path: Path, default_level: str) -> list[TelemetryRecord]:
    # Split on newlines only, not splitlines(): JSON keeps characters such as
    # U+2028 unescaped inside strings.
    lines = path.read_text(encoding="utf-8").split("\n")
    return [_record(line, default_level) for line in lines if line]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("file", type=Path, help="the old JSON Lines file")
    args = parser.parse_args(argv)
    config = load_config()
    records = read_file(args.file, config.telemetry.contract.levels.default)
    engine = make_engine(config.database.resolved_url)
    upgrade(engine)
    store = TelemetryStore(config, make_session_factory(engine))
    store.append(records)
    engine.dispose()
    print(f"Put {len(records)} events in the change feed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
