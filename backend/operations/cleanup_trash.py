"""Purge expired Trash locally or from a scheduled maintenance task."""

from __future__ import annotations

import argparse
import time

from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.api.trash import purge_expired_trash
from backend.db.session import get_engine

BATCH_SIZE = 25


def cleanup_batch(db: Session) -> tuple[int, int]:
    if db.get_bind().dialect.name != "postgresql":
        return purge_expired_trash(db, limit=BATCH_SIZE)
    db.execute(text("SET LOCAL statement_timeout = '30s'"))
    purged, deferred = db.execute(
        text("SELECT purged, deferred FROM novaq_purge_expired_trash(:batch_size)"),
        {"batch_size": BATCH_SIZE},
    ).one()
    db.commit()
    return int(purged), int(deferred)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--watch", action="store_true", help="Repeat cleanup every 15 minutes.")
    args = parser.parse_args()
    while True:
        purged = failed = 0
        with Session(get_engine()) as db:
            for _ in range(10):
                count, deferred = cleanup_batch(db)
                purged += count
                failed += deferred
                if count + deferred < BATCH_SIZE:
                    break
        print(f"Trash cleanup: {purged} purged, {failed} deferred.", flush=True)
        if not args.watch:
            return int(failed > 0)
        time.sleep(15 * 60)


if __name__ == "__main__":
    raise SystemExit(main())
