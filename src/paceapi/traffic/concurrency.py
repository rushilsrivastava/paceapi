"""Concurrency limits: a bound on how many requests run at the same time."""

import asyncio
import functools
import math
from collections import OrderedDict
from collections.abc import Callable, Coroutine, Generator
from contextlib import contextmanager
from typing import Final, Never, Protocol, final, overload

from paceapi.policies import MissingKeyPolicy

__all__ = [
    "ConcurrencyLimit",
    "Slot",
]

type Key = str | Callable[..., str | int | None]
"""The per-caller key: an endpoint parameter name, or a callable over endpoint parameters."""


class HeldEndpoint(Protocol):
    """Return type of [`ConcurrencyLimit.held`][paceapi.traffic.concurrency.ConcurrencyLimit.held].

    A decorator that accepts a sync or async endpoint and returns an async
    function with the same parameters.
    """

    @overload
    def __call__[**P, T](
        self, endpoint: Callable[P, Coroutine[object, Never, T]], /
    ) -> Callable[P, Coroutine[object, object, T]]: ...
    @overload
    def __call__[**P, T](
        self, endpoint: Callable[P, T], /
    ) -> Callable[P, Coroutine[object, object, T]]: ...


@final
class Slot:
    """A slot among the in-flight requests, held until it is released.

    Returned by
    [`ConcurrencyLimit.acquire`][paceapi.traffic.concurrency.ConcurrencyLimit.acquire]
    and [`LoadShedder.admit`][paceapi.traffic.shed.LoadShedder.admit].
    Release it in a `finally` block, so that it is released however the
    work ends.
    """

    __slots__ = ("_let_go",)

    def __init__(self, let_go: Callable[[], None] | None) -> None:
        self._let_go = let_go

    def release(self) -> None:
        """Release the slot. Releasing it a second time does nothing."""
        let_go, self._let_go = self._let_go, None
        if let_go is not None:
            let_go()


class _Pool:
    """The places of one key: how many are held, and who is in line for the next."""

    __slots__ = ("held", "waiting")

    def __init__(self) -> None:
        self.held = 0
        # In the order they came. Whoever leaves the line is taken out of it at once,
        # wherever they stand, at no more cost than whoever is at its front.
        self.waiting: OrderedDict[asyncio.Future[None], None] = OrderedDict()


@final
class ConcurrencyLimit:
    """Limit how many requests run at the same time.

    ```python
    reports = ConcurrencyLimit(10, wait=0.5)

    slot = await reports.acquire()
    if slot is None:
        # Saturated: all 10 slots are held, and none was released within 0.5 seconds.
        raise ConcurrencyLimitExceeded(reports)
    try:
        ...  # the work
    finally:
        slot.release()
    ```

    A rate limit bounds frequency. A concurrency limit bounds in-flight
    parallelism, which protects a finite resource such as a database
    connection pool, a slow upstream, or worker memory.

    - **Per-key limits:** `await limit.acquire("user:42")` gives each key
      its own slots. State exists only while a key has active or queued
      requests, so idle keys use no memory.
    - **Per process:** Slots are local to the process. With several
      workers, a limit of 10 allows 10 in each.

    Args:
        limit: The number of slots for each key. At least 1.
        wait: How many seconds a request queues for a slot when all are
            held. Queued requests receive released slots in FIFO order.
            With 0, the default, requests are not queued. The queue
            length is unbounded; only each request's wait is bounded.
            Keep `wait` short, and let the server bound how many requests
            a process holds open.
        retry_after: How many seconds a rejected request is asked to wait
            before retrying.
        enabled: Whether the limit is enforced. When false, every request
            gets a slot and nothing is counted. It can be changed at any
            time with `limit.enabled = False`.

    Raises:
        TypeError: If an option has the wrong type.
        ValueError: If `limit` is less than 1, `wait` is negative or not
            finite, or `retry_after` is not positive and finite.

    Attributes:
        limit: The number of slots for each key.
        wait: How many seconds a request queues for a slot.
        retry_after: How many seconds a rejected request is asked to
            wait.
    """

    def __init__(
        self, limit: int, *, wait: float = 0.0, retry_after: float = 1.0, enabled: bool = True
    ) -> None:
        self.limit: Final = _at_least_one(limit)
        self.wait: Final = _seconds("wait", wait, least="zero or more")
        self.retry_after: Final = _seconds("retry_after", retry_after, least="more than zero")
        self._on = _yes_or_no(enabled)
        self._blocks = 0
        self._pools: dict[str | None, _Pool] = {}
        self._in_flight = 0

    def __repr__(self) -> str:
        wait = f", wait={self.wait:g}" if self.wait else ""
        return f"ConcurrencyLimit({self.limit}{wait})"

    @property
    def in_flight(self) -> int:
        """The number of slots currently held, across all keys."""
        return self._in_flight

    @property
    def enabled(self) -> bool:
        """Whether the limit is currently enforced.

        False while the limit is switched off, and inside a
        [`disabled`][paceapi.traffic.concurrency.ConcurrencyLimit.disabled]
        block. Setting it inside such a block takes effect when the block
        exits.
        """
        return self._on and not self._blocks

    @enabled.setter
    def enabled(self, enabled: bool) -> None:
        self._on = _yes_or_no(enabled)

    @contextmanager
    def disabled(self) -> Generator[None, None, None]:
        """Disable the limit for the duration of a `with` block.

        Intended for tests that do not exercise the limit. The limit is
        disabled for every task in the process, not only for the one that opened
        the block. Blocks can be nested and can overlap. The limit is
        enforced again when the last block exits, if it was enabled
        before.
        """
        self._blocks += 1
        try:
            yield
        finally:
            self._blocks -= 1

    def held(
        self, *, key: Key | None = None, on_missing_key: MissingKeyPolicy = "raise"
    ) -> HeldEndpoint:
        """Hold a slot for each request to an endpoint.

        ```python
        @app.get("/reports/{month}")
        @reports.held()
        async def report(month: str) -> Report: ...
        ```

        Place it on the endpoint itself, below the route decorator. A slot
        is acquired before the endpoint is called. When no slot is
        available, the request is rejected with `503` and `Retry-After`,
        raised as a
        [`ConcurrencyLimitExceeded`][paceapi.traffic.exceeded.ConcurrencyLimitExceeded].

        The slot is released when the work completes:

        - **Endpoints returning a `Response`:** Released once the response
          has been sent: after the last chunk of a streamed body and any
          background task attached to it, or when the client disconnects.
        - **Endpoints returning a value:** Released when the endpoint
          returns. FastAPI builds the response from the value afterwards.
        - **Responses that are never sent:** When something after the
          endpoint fails or responds instead, the slot is released no
          later than the end of the request. That is the end of the task
          the endpoint was called in, which is also the task Starlette and
          FastAPI send the response in. Code of your own that calls a
          decorated endpoint in one task and sends its return value from
          another holds the slot only until the first task ends.

        A sync `def` endpoint runs in a worker thread, as it does under
        FastAPI. FastAPI's handling of its result afterwards, such as
        response model validation, then runs on the event loop and not in
        that thread.

        Under a decorator that responds without calling the endpoint, as
        [`Namespace.response`][paceapi.cache.namespace.Namespace.response]
        does on a cache hit, a request served that way acquires no slot.

        Args:
            key: The key that gives each caller its own slots: the name of
                an endpoint parameter, or a callable over endpoint
                parameters that returns a `str` or an `int`.
            on_missing_key: What to do when the key returns `None` or a
                blank string, which means the request has no key.
                `"raise"` fails the request with
                [`MissingKeyError`][paceapi.errors.MissingKeyError], so
                that a key that returns nothing cannot disable the limit
                unnoticed. `"skip"` allows the request without acquiring a
                slot.

        Returns:
            A decorator for a sync or async endpoint. The decorated
            endpoint is async.

        Raises:
            TypeError: If `key` is neither a name nor a callable. At
                decoration time, if `key` names something that is not a
                parameter of the endpoint, or the endpoint is a generator
                function or a WebSocket endpoint.
            ValueError: If `on_missing_key` is not a recognized value.
        """
        from paceapi.integrations import _places  # noqa: PLC0415 - only this needs a response

        return _places.held(self, key=key, on_missing_key=on_missing_key)

    async def acquire(self, key: str | None = None) -> Slot | None:
        """Acquire a slot, queueing for one if `wait` is set.

        Args:
            key: The key whose slots to acquire from, for per-key limits.
                `None` uses the slots that belong to no key.

        Returns:
            The slot, to release when the work is done, or `None` if all
            slots were held and none was released in time.

        Raises:
            TypeError: If the key is neither a `str` nor `None`.
        """
        _text_or_none(key)
        if not self.enabled:
            return Slot(None)  # holds nothing, and letting it go frees nothing
        pool = self._pools.get(key)
        if pool is None:
            pool = self._pools[key] = _Pool()
        if pool.held < self.limit:
            # Nobody is in line: a place that is let go is handed straight to whoever is.
            pool.held += 1
            self._in_flight += 1
            return self._place(key, pool)
        if not self.wait:
            return None
        turn: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        pool.waiting[turn] = None
        try:
            async with asyncio.timeout(self.wait):
                await turn
        except TimeoutError:
            if _handed(turn):
                return self._place(key, pool)  # in the same moment as the wait ran out
            self._left(pool, turn)
            return None
        except asyncio.CancelledError:
            if _handed(turn):
                # Theirs already, and nobody else knows it: it goes to whoever is next.
                self._let_go(key, pool)
            else:
                self._left(pool, turn)
            raise
        return self._place(key, pool)

    def _place(self, key: str | None, pool: _Pool) -> Slot:
        return Slot(functools.partial(self._let_go, key, pool))

    def _let_go(self, key: str | None, pool: _Pool) -> None:
        """Hand a place to whoever is next in line, or free it if nobody is."""
        while pool.waiting:
            turn, _ = pool.waiting.popitem(last=False)
            if not turn.done():
                turn.set_result(None)  # theirs from now: never free in between
                return
        pool.held -= 1
        self._in_flight -= 1
        if not pool.held:
            # Nobody holds a place for this key, and so nobody waits for one either:
            # there is a line only while every place is held.
            self._pools.pop(key, None)

    def _left(self, pool: _Pool, turn: "asyncio.Future[None]") -> None:
        """Take someone who stopped waiting out of the line."""
        pool.waiting.pop(turn, None)  # gone already if a place let go has passed them over


def _handed(turn: "asyncio.Future[None]") -> bool:
    """Whether a place was handed to someone in line before they stopped waiting."""
    return turn.done() and not turn.cancelled()


def _at_least_one(value: object) -> int:
    described = f"limit must be a whole number, at least 1; got {value!r}."
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(described)
    if value < 1:
        raise ValueError(described)
    return value


def _seconds(name: str, value: object, *, least: str) -> float:
    described = f"{name} must be a number of seconds, {least} and finite; got {value!r}."
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(described)
    enough = value >= 0 if least == "zero or more" else value > 0
    if not (enough and math.isfinite(value)):
        raise ValueError(described)
    return float(value)


def _yes_or_no(value: object) -> bool:
    if not isinstance(value, bool):
        msg = f"enabled must be True or False; got {value!r}."
        raise TypeError(msg)
    return value


def _text_or_none(value: object) -> None:
    if value is not None and not isinstance(value, str):
        msg = f"A key must be text or None; got {value!r}."
        raise TypeError(msg)
