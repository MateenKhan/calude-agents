"""One-time importer: JSON task files -> sqlite tasks.db (idempotent upsert).

Reads every ``state_dir()/tasks/*.json`` written by the legacy JSON store and
upserts it into the sqlite db by id, so re-running is safe. New ``branch`` column
is left NULL for legacy rows unless the JSON already carries one.

Run:  python3 -m orchestrator.migrate_tasks_to_db
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from orchestrator import taskdb
from orchestrator.paths import state_dir


def migrate(tasks_dir: Path | None = None) -> dict:
    tasks_dir = tasks_dir or (state_dir() / "tasks")
    taskdb.init_db()

    imported, skipped, errors = 0, 0, []
    for p in sorted(tasks_dir.glob("t*.json")):
        try:
            task = json.loads(p.read_text())
        except (ValueError, OSError) as exc:
            errors.append(f"{p.name}: {exc}")
            skipped += 1
            continue
        if not isinstance(task, dict) or "id" not in task:
            errors.append(f"{p.name}: missing id / not an object")
            skipped += 1
            continue
        taskdb.upsert(task)
        imported += 1

    return {"imported": imported, "skipped": skipped,
            "errors": errors, "db": taskdb.db_path(),
            "source": str(tasks_dir)}


if __name__ == "__main__":
    result = migrate()
    print(json.dumps(result, indent=2))
    if result["errors"]:
        print(f"\n{len(result['errors'])} file(s) skipped.", file=sys.stderr)
