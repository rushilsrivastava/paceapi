"""The examples for Extending, each held to what the project holds its own to."""

import asyncio
import sqlite3
from pathlib import Path
from typing import cast

import pytest
from fastapi.testclient import TestClient

from paceapi import Limiter
from paceapi.ratelimit.algorithms import FixedWindow
from paceapi.rates import MINUTE, Rate
from paceapi.stores.limiting import Bucket, LimiterStore
from paceapi.testing import FrozenClock
from tests.examples.test_examples import load
from tests.ratelimit import test_algorithm_contract as contract
from tests.stores.conformance import LimiterStoreContract

sqlite_store = load("store_sqlite")
own_window = load("algorithm_window")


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
        with sqlite3.connect(tmp_path / "limits.db") as db:
            assert [key for (key,) in db.execute("SELECT key FROM buckets")] == ["d"]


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
    rule(algorithm=own_window.WindowFromFirstUse())  # type: ignore[operator]  # pyright: ignore[reportCallIssue] - a test called as a function


# --8<-- [end:rules]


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
