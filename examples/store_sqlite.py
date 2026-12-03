"""A store of your own: a limiter's counts in a SQLite file, shared by every worker process."""

import asyncio
import json
import sqlite3
import tempfile
import time
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

from fastapi import Depends, FastAPI

from paceapi import Limiter
from paceapi.stores.limiting import Bucket, BucketState, Decision, evaluate

TABLE = "CREATE TABLE IF NOT EXISTS buckets (key TEXT PRIMARY KEY, state TEXT, expires REAL)"
# Every call deletes expired rows; the index avoids a full table scan under the lock.
INDEX = "CREATE INDEX IF NOT EXISTS buckets_expires ON buckets (expires)"
SAVE = """
    INSERT INTO buckets VALUES (?, ?, ?)
    ON CONFLICT (key) DO UPDATE SET state = excluded.state, expires = excluded.expires
"""


# --8<-- [start:store]
class SQLiteStore:
    """One row per bucket, evaluated and updated inside a single transaction."""

    def __init__(self, path: Path | str) -> None:
        self._path = str(path)
        # The table is created on first use, so constructing a store does no I/O.
        self._made = False

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        # sqlite3 is blocking, so run the step in a worker thread.
        return await asyncio.to_thread(self._step, buckets, now, cost=cost, force=force)

    def _step(
        self, buckets: Sequence[Bucket], now: float | None, *, cost: int, force: bool
    ) -> list[Decision]:
        # One connection per call: SQLite's write lock is the only lock, shared by
        # every thread and process using the file.
        with closing(self._open()) as db:
            db.execute("BEGIN IMMEDIATE")  # take the write lock before reading
            try:
                # `now=None` means the store's own clock. Read it once the lock is held,
                # so steps are timed in the order they are applied. Processes on one host
                # share it; a store shared across hosts should read time from one source.
                moment = time.time() if now is None else now
                db.execute("DELETE FROM buckets WHERE expires <= ?", (moment,))
                states = [self._read(db, bucket.key) for bucket in buckets]
                # `evaluate` applies the all-or-nothing rule: it returns new states
                # only if every bucket admitted the cost, or the cost was forced.
                new_states, decisions = evaluate(
                    buckets, states, cost=cost, force=force, now=moment
                )
                if new_states is not None:
                    for bucket, state, decision in zip(buckets, new_states, decisions, strict=True):
                        # `reset_after` is the state's TTL; zero means nothing to keep.
                        if decision.reset_after <= 0:
                            db.execute("DELETE FROM buckets WHERE key = ?", (bucket.key,))
                            continue
                        expires = moment + decision.reset_after
                        db.execute(SAVE, (bucket.key, json.dumps(state), expires))
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
            return decisions

    def _open(self) -> sqlite3.Connection:
        # `isolation_level=None`: transactions are managed explicitly above.
        db = sqlite3.connect(self._path, isolation_level=None, timeout=5)
        if not self._made:
            db.execute(TABLE)
            db.execute(INDEX)
            self._made = True
        return db

    @staticmethod
    def _read(db: sqlite3.Connection, key: str) -> BucketState | None:
        row = db.execute("SELECT state FROM buckets WHERE key = ?", (key,)).fetchone()
        return None if row is None else tuple(json.loads(row[0]))


# --8<-- [end:store]


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    @app.get("/", dependencies=[Depends(limiter.limit("5/minute"))])
    async def home() -> dict[str, str]:
        return {"hello": "world"}

    return app


# --8<-- [start:limiter]
# A limiter takes it as it takes any store. Every worker that opens the same file
# counts against the same limits.
limiter = Limiter(SQLiteStore(Path(tempfile.gettempdir()) / "paceapi-limits.db"))
# --8<-- [end:limiter]
app = create_app(limiter)
