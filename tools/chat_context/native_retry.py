"""Read-only pre-read gate for the desktop ChatGPT collector."""

import argparse
from datetime import datetime
import json
import math
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

from . import background

BERLIN = ZoneInfo("Europe/Berlin")
WEEKLY_PROBES = 2


def timestamp(value):
    """Normalize native epoch seconds/milliseconds or timezone-aware ISO dates."""
    try:
        if isinstance(value, bool):
            return None
        if isinstance(value, str):
            try:
                value = float(value)
            except ValueError:
                moment = datetime.fromisoformat(value)
                return moment.timestamp() if moment.tzinfo else None
        if isinstance(value, (int, float)) and math.isfinite(value) and value > 0:
            return value / 1000 if value >= 1e12 else value
    except (ValueError, OverflowError):
        pass
    return None


def select(sessions, observed, now):
    """Decide from metadata before any read_thread calls or queue updates."""
    local_date = now.astimezone(BERLIN).date()
    result = {}
    unknown = []
    probes_used = 0
    for sid in sorted(sessions.keys() | observed.keys()):
        record = sessions.get(sid, {})
        if record.get("status") != "blocked":
            result[sid] = "normal"
            continue
        incoming = timestamp(observed.get(sid))
        previous = timestamp(record.get("observed_updated_at"))
        if incoming is not None and previous is not None:
            # Do not let stale listings roll a watermark back.
            result[sid] = "source_changed" if incoming > previous else "defer_unchanged"
            continue
        result[sid] = "defer_unverified_timestamp"
        last = timestamp(record.get("last_attempt"))
        if local_date.weekday() != 0:
            continue
        if last is not None and datetime.fromtimestamp(last, BERLIN).date() == local_date:
            probes_used += 1
            continue
        retry = timestamp(record.get("retry_after"))
        if retry is None or retry <= now.timestamp():
            unknown.append((last or 0, sid))
    for _, sid in sorted(unknown)[:max(0, WEEKLY_PROBES - probes_used)]:
        result[sid] = "weekly_probe"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue", type=Path,
                        default=background.STATE / "native-daily" / "queue.json")
    args = parser.parse_args()
    observed = json.load(sys.stdin)
    if not isinstance(observed, dict):
        parser.error("stdin must be an object mapping discovered ChatGPT IDs to timestamps")
    queue = json.loads(args.queue.read_text()) if args.queue.exists() else {"sessions": {}}
    print(json.dumps(select(queue["sessions"], observed, datetime.now(BERLIN)), sort_keys=True))


if __name__ == "__main__":
    main()
