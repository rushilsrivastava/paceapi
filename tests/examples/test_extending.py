"""The examples for Extending, each held to what the project holds its own to."""

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import cast

import pytest
from fastapi.testclient import TestClient

from paceapi import Cache, Limiter, MemoryStore
from paceapi.cache.serializers import JSONSerializer
from paceapi.ratelimit.algorithms import FixedWindow
from paceapi.rates import MINUTE, Rate
from paceapi.stores.limiting import Bucket, LimiterStore
from paceapi.testing import FrozenClock
from tests.examples.test_examples import load
from tests.ratelimit import test_algorithm_contract as contract
from tests.stores.conformance import LimiterStoreContract, Probe

sqlite_store = load("store_sqlite")
own_window = load("algorithm_window")
compressed = load("serializer_compressed")
own_headers = load("header_style")


# --8<-- [start:contract]
class TestTheSQLiteStore(LimiterStoreContract):
    """The example store passes every test the memory and Redis stores pass."""

    @pytest.fixture
    def store(self, tmp_path: Path) -> LimiterStore:
        return cast("LimiterStore", sqlite_store.SQLiteStore(tmp_path / "limits.db"))

    # --8<-- [end:contract]

    async def test_two_processes_with_one_file_share_one_count(self, tmp_path: Path) -> None:
        # Two stores on one file stand for two worker processes.
        one = sqlite_store.SQLiteStore(tmp_path / "limits.db")
        other = sqlite_store.SQLiteStore(tmp_path / "limits.db")
        bucket = Bucket("k", FixedWindow(), Rate(10, 60.0))
        results = await asyncio.gather(
            *(
                store.apply([bucket], cost=1, force=False, now=0.0)
                for _ in range(25)
                for store in (one, other)
            )
        )
        assert sum(decisions[0].allowed for decisions in results) == 10

    async def test_what_has_run_out_is_removed_and_not_only_passed_over(
        self, tmp_path: Path
    ) -> None:
        store = sqlite_store.SQLiteStore(tmp_path / "limits.db")
        rate = Rate(1, 10.0)
        for key in ("a", "b", "c"):
            await store.apply([Bucket(key, FixedWindow(), rate)], cost=1, force=False, now=0.0)
        await store.apply([Bucket("d", FixedWindow(), rate)], cost=1, force=False, now=60.0)
        with closing(sqlite3.connect(tmp_path / "limits.db")) as db:
            assert [key for (key,) in db.execute("SELECT key FROM buckets")] == ["d"]

    async def test_a_state_that_says_nothing_is_not_kept_for_a_clock_set_back_to_find(
        self, tmp_path: Path
    ) -> None:
        store = sqlite_store.SQLiteStore(tmp_path / "limits.db")
        rate = Rate(1, 60.0)
        await store.apply([Bucket("k", Probe(keep=0.0), rate)], cost=1, force=False, now=10.0)
        (earlier,) = await store.apply(
            [Bucket("k", Probe(keep=5.0), rate)], cost=1, force=False, now=9.0
        )
        assert earlier.remaining == 0  # it was handed no state

    async def test_a_count_that_waited_for_the_lock_is_timed_from_when_it_was_made(
        self, tmp_path: Path
    ) -> None:
        # Timed from before the wait, a count could be written with an earlier time than
        # one another process made meanwhile, and that later count thrown away as a clock
        # set back.
        path = tmp_path / "limits.db"
        store = sqlite_store.SQLiteStore(path)
        bucket = Bucket("k", own_window.WindowFromFirstUse(), Rate(1, 60.0))
        await store.apply([bucket], cost=0, force=False, now=None)  # the table is made
        with closing(sqlite3.connect(path, isolation_level=None)) as other:
            other.execute("BEGIN IMMEDIATE")  # another process holds the write lock
            waiting = asyncio.create_task(store.apply([bucket], cost=1, force=False, now=None))
            await asyncio.sleep(0.2)
            let_go = time.time()
            other.execute("COMMIT")
            await asyncio.wait_for(waiting, 5)
        with closing(sqlite3.connect(path)) as db:
            (state,) = db.execute("SELECT state FROM buckets WHERE key = 'k'").fetchone()
        started, _used = json.loads(state)
        assert started >= let_go


def test_the_example_store_opens_nothing_until_it_is_asked(tmp_path: Path) -> None:
    # Made where an app is defined, it would otherwise leave a file wherever it was imported.
    sqlite_store.SQLiteStore(tmp_path / "limits.db")
    assert not (tmp_path / "limits.db").exists()


@pytest.mark.anyio
async def test_what_has_run_out_is_found_without_reading_every_row(tmp_path: Path) -> None:
    # Every call sweeps what has run out, inside the one lock there is. Without an index
    # that reads the whole table, and a busy store is then slower than its limiter waits.
    store = sqlite_store.SQLiteStore(tmp_path / "limits.db")
    await store.apply([Bucket("k", FixedWindow(), Rate(1, 10.0))], cost=1, force=False, now=0.0)
    with closing(sqlite3.connect(tmp_path / "limits.db")) as db:
        plan = db.execute("EXPLAIN QUERY PLAN DELETE FROM buckets WHERE expires <= 5").fetchall()
    assert any("INDEX" in str(step[-1]) for step in plan)


def test_the_example_app_counts_in_the_file(tmp_path: Path) -> None:
    app = sqlite_store.create_app(Limiter(sqlite_store.SQLiteStore(tmp_path / "limits.db")))
    with TestClient(app) as client:
        answers = [client.get("/").status_code for _ in range(6)]
    assert answers == [200, 200, 200, 200, 200, 429]


# --8<-- [start:rules]
@pytest.mark.parametrize(
    "rule",
    [
        contract.test_decisions_are_well_formed,
        contract.test_a_denied_request_changes_nothing_for_the_ones_after_it,
        contract.test_state_can_be_dropped_once_reset_after_has_passed,
        contract.test_a_cost_of_zero_never_uses_anything_up,
    ],
)
def test_the_example_algorithm_keeps_every_rule_the_built_in_ones_keep(rule: object) -> None:
    rule(algorithm=own_window.WindowFromFirstUse())  # type: ignore[operator]  # pyright: ignore[reportCallIssue]  # ty: ignore[not-callable] - a test called as a function


# --8<-- [end:rules]


# --8<-- [start:by-hand]
def test_a_forced_cost_is_counted_and_still_says_it_did_not_fit() -> None:
    window, rate = own_window.WindowFromFirstUse(), Rate(3, MINUTE)
    state, _ = window.step(None, rate, 0.0, 3, force=False)
    state, forced = window.step(state, rate, 1.0, 2, force=True)
    assert not forced.allowed
    assert state[1] == 5  # counted all the same
    _, after = window.step(state, rate, 2.0, 0, force=False)
    assert after.remaining == 0


def test_a_clock_set_back_cannot_shut_a_bucket_for_longer_than_a_period() -> None:
    window, rate = own_window.WindowFromFirstUse(), Rate(3, MINUTE)
    full, _ = window.step(None, rate, 10_000.0, 3, force=False)
    # Set back by less than a period: nothing is forgotten, and the wait is one period.
    state, soon = window.step(full, rate, 9_990.0, 1, force=False)
    assert not soon.allowed
    assert soon.retry_after == rate.period
    assert state[0] == 9_990.0  # the window is not left beginning ahead of now
    # Set back by more than a period: what was counted is thrown away.
    _, long_ago = window.step(full, rate, 100.0, 1, force=False)
    assert long_ago.allowed


# --8<-- [end:by-hand]


@pytest.mark.anyio
async def test_a_window_begins_with_the_callers_first_request() -> None:
    clock = FrozenClock(start=1_000_055.0)  # five seconds before the minute is up
    limiter = Limiter(clock=clock, algorithm=own_window.WindowFromFirstUse())
    rate = Rate(3, MINUTE)
    assert [(await limiter.hit("ada", rate)).allowed for _ in range(4)] == [True, True, True, False]
    clock.advance(10)  # a new minute by the clock, and no new window for ada
    late = await limiter.hit("ada", rate)
    assert not late.allowed
    assert late.retry_after == pytest.approx(50.0)
    assert (await limiter.hit("grace", rate)).allowed  # whose window begins now
    clock.advance(50)
    assert (await limiter.hit("ada", rate)).remaining == 2


def test_the_example_app_counts_in_windows_of_each_callers_own() -> None:
    clock = FrozenClock(start=1_000_055.0)
    limiter = Limiter(clock=clock, algorithm=own_window.WindowFromFirstUse())
    with TestClient(own_window.create_app(limiter)) as client:
        assert [client.get("/").status_code for _ in range(6)] == [200] * 5 + [429]
        clock.advance(10)
        assert client.get("/").status_code == 429
        clock.advance(50)
        assert client.get("/").status_code == 200


def test_the_example_serializer_keeps_a_report_as_a_report_in_fewer_bytes() -> None:
    before = len(compressed.LOADS)
    with TestClient(compressed.create_app(Cache())) as client:
        first = client.get("/reports/2026-11")
        again = client.get("/reports/2026-11")
    assert first.json() == again.json()
    assert first.json()["month"] == "2026-11"
    assert len(compressed.LOADS) == before + 1  # made once, and read back the second time
    report = compressed.Report(month="2026-11", lines=["nothing to report"] * 500)
    small = compressed.Compressed().dumps(report, compressed.Report)
    assert len(small) * 10 < len(JSONSerializer().dumps(report, compressed.Report))
    assert compressed.Compressed().loads(small, compressed.Report) == report


def test_bytes_that_are_not_the_example_serializers_are_a_value_error() -> None:
    with pytest.raises(ValueError, match="not compressed JSON"):
        compressed.Compressed().loads(b"plainly not", compressed.Report)


@pytest.mark.anyio
async def test_what_another_serializer_kept_is_a_miss_and_not_an_error() -> None:
    store = MemoryStore()
    plain = Cache(store, ttl=60).namespace("report")
    small = Cache(store, ttl=60, serializer=compressed.Compressed()).namespace("report")
    await plain.set("2026-11", {"month": "2026-11"})
    assert await small.get("2026-11") is None  # kept under another serializer's name
    await small.set("2026-11", {"month": "2026-11"})
    assert await small.get("2026-11") == {"month": "2026-11"}


def test_the_example_header_style_says_when_by_the_clock() -> None:
    now = 1_700_000_040.0  # the first second of a minute
    style = own_headers.ResetAtAClockTime(clock=lambda: now)
    limiter = Limiter(clock=FrozenClock(start=now), algorithm=FixedWindow(), header_style=style)
    with TestClient(own_headers.create_app(limiter)) as client:
        answer = client.get("/")
    assert answer.headers["x-ratelimit-limit"] == "5"
    assert answer.headers["x-ratelimit-remaining"] == "4"
    assert answer.headers["x-ratelimit-reset"] == "1700000100"  # a time: when the minute is up
