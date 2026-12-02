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
from paceapi.stores.limiting import Bucket, Decision, State, evaluate

TABLE = "CREATE TABLE IF NOT EXISTS buckets (key TEXT PRIMARY KEY, state TEXT, expires REAL)"
# Every call sweeps what has run out. Without this it would read every row to find it.
INDEX = "CREATE INDEX IF NOT EXISTS buckets_expires ON buckets (expires)"
SAVE = """
    INSERT INTO buckets VALUES (?, ?, ?)
    ON CONFLICT (key) DO UPDATE SET state = excluded.state, expires = excluded.expires
"""


# --8<-- [start:store]
class SQLiteStore:
    """Keeps each bucket's state in a row, and steps it inside one transaction."""

    def __init__(self, path: Path | str) -> None:
        self._path = str(path)
        # The table is made when the store is first asked: making a store opens nothing.
        self._made = False

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        # `None` asks for the store's own clock. Every process on this machine reads the
        # same one; a store on another machine should ask that machine for the time.
        moment = time.time() if now is None else now
        # sqlite3 blocks, and the event loop must not be blocked: the step runs in a thread.
        return await asyncio.to_thread(self._step, buckets, moment, cost=cost, force=force)

    def _step(
        self, buckets: Sequence[Bucket], moment: float, *, cost: int, force: bool
    ) -> list[Decision]:
        # A connection for each call. SQLite's own lock is then the only one there is,
        # and it is the one that other threads and other processes wait on too.
        with closing(self._open()) as db:
            db.execute("BEGIN IMMEDIATE")  # nobody else writes until this is over
            try:
                db.execute("DELETE FROM buckets WHERE expires <= ?", (moment,))
                states = [self._read(db, bucket.key) for bucket in buckets]
                # The rule every store keeps, in one place: the new states are for
                # storing only if every bucket had room, or the cost was forced.
                new_states, decisions = evaluate(
                    buckets, states, cost=cost, force=force, now=moment
                )
                if new_states is not None:
                    for bucket, state, decision in zip(buckets, new_states, decisions, strict=True):
                        # A state is kept for as long as it says anything: after
                        # `reset_after` seconds it is as good as no state at all.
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
        # `isolation_level=None`: transactions begin and end where this file says so.
        db = sqlite3.connect(self._path, isolation_level=None, timeout=5)
        if not self._made:
            db.execute(TABLE)
            db.execute(INDEX)
            self._made = True
        return db

    @staticmethod
    def _read(db: sqlite3.Connection, key: str) -> State | None:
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
