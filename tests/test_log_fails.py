"""A line of the log that cannot be written changes nothing a limiter or a cache does."""

import asyncio
import logging
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from paceapi import Cache, Limiter
from paceapi._logs import say
from paceapi.observe import DecisionEvent, StoreErrorEvent
from tests.cache.test_events import Raising
from tests.ratelimit.failing import Queued, Switchable, failing, hit
from tests.ratelimit.test_line import Gated, behind_a_slow_call

pytestmark = pytest.mark.anyio


class Broken(logging.Handler):
    """A handler of an app's own that cannot write what it is given, and says so by raising."""

    def __init__(self) -> None:
        super().__init__()
        self.given = 0

    def emit(self, record: logging.LogRecord) -> None:
        del record
        self.given += 1
        msg = "no space left on device"
        raise OSError(msg)


@pytest.fixture
def broken() -> Iterator[Broken]:
    """The `paceapi` logger with a handler that raises on every line."""
    log, handler = logging.getLogger("paceapi"), Broken()
    log.addHandler(handler)
    try:
        yield handler
    finally:
        log.removeHandler(handler)


async def test_a_store_that_fails_is_answered_by_the_policy_all_the_same(broken: Broken) -> None:
    limiter, store, _, seen = failing()
    taken = await hit(limiter, 3)
    assert [decision.allowed for decision in taken] == [True] * 3
    assert (store.calls, len(seen.failed)) == (3, 3)
    assert broken.given == 1  # the outage was to be logged, once


async def test_a_long_line_leaves_the_stores_answer_as_it_was(broken: Broken) -> None:
    # Taken for the store failing, the line that could not be written would send a
    # request the store has counted to the fallback, to be counted again.
    slow, fallback = Gated(), Switchable()
    store = Queued(slow, room=1)
    limiter = Limiter(store, fallback=fallback, store_timeout=0.03)
    decision = await behind_a_slow_call(limiter, store, slow, for_seconds=0.08)
    assert decision.allowed
    assert fallback.calls == 0
    assert broken.given == 1  # the long wait was to be logged


class Raises:
    """An observer that raises, which is logged."""

    def on_decision(self, event: DecisionEvent) -> None:
        del event
        msg = "an observer of the app's own"
        raise ValueError(msg)

    def on_store_error(self, event: StoreErrorEvent) -> None:
        del event


async def test_an_observer_that_raises_is_gone_past_all_the_same(broken: Broken) -> None:
    limiter = Limiter(observers=[Raises()])
    assert (await limiter.hit("user:1", "5/minute")).allowed
    assert broken.given == 1


async def test_a_cache_observer_that_raises_is_gone_past_all_the_same(broken: Broken) -> None:
    users = Cache(ttl=60, observers=[Raising()]).namespace("user")
    await users.set("count", 1)
    assert await users.get("count") == 1
    assert broken.given == 1


async def test_a_line_of_the_log_says_where_in_the_library_it_was_written(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # And not the one place every line goes through, which would say nothing.
    limiter, _, _, _ = failing()
    with caplog.at_level(logging.WARNING, logger="paceapi"):
        await hit(limiter, 1)
    (record,) = caplog.records
    assert (record.module, record.funcName) == ("_reporting", "store_failed")


async def test_what_an_observer_raised_is_logged_with_it(caplog: pytest.LogCaptureFixture) -> None:
    limiter = Limiter(observers=[Raises()])
    with caplog.at_level(logging.ERROR, logger="paceapi"):
        await limiter.hit("user:1", "5/minute")
    (record,) = caplog.records
    assert isinstance(record.exc_info, tuple)
    assert isinstance(record.exc_info[1], ValueError)


def test_a_line_that_cannot_be_written_is_said_where_logging_says_such_things(
    broken: Broken, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # As `logging` does for the errors of its own handlers: on standard error, unless
    # the app has asked it not to.
    say(logging.ERROR, "a line")
    assert "OSError: no space left on device" in capsys.readouterr().err
    monkeypatch.setattr(logging, "raiseExceptions", False)
    say(logging.ERROR, "a line")
    assert capsys.readouterr().err == ""
    assert broken.given == 2


def test_a_process_with_nowhere_to_say_it_says_nothing(
    broken: Broken, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stderr", None)  # as under pythonw, or a service with no console
    say(logging.ERROR, "a line")
    assert broken.given == 1


@pytest.mark.parametrize("stop", [KeyboardInterrupt, asyncio.CancelledError])
def test_what_stops_a_program_is_not_kept_in_by_the_log(stop: type[BaseException]) -> None:
    class Stops(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            raise stop

    log, handler = logging.getLogger("paceapi"), Stops()
    log.addHandler(handler)
    try:
        with pytest.raises(stop):
            say(logging.ERROR, "a line")
    finally:
        log.removeHandler(handler)


def test_every_line_the_library_logs_goes_through_the_one_place() -> None:
    # Written straight to a logger, a line could again raise what a handler raised.
    source = Path(__file__).resolve().parents[1] / "src" / "paceapi"
    direct = re.compile(r"getLogger\(|\blogging\.(debug|info|warning|error|exception|critical)\(")
    elsewhere = sorted(
        str(path.relative_to(source))
        for path in source.rglob("*.py")
        if path.name != "_logs.py" and direct.search(path.read_text())
    )
    assert elsewhere == []
