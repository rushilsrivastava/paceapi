"""So many requests in flight at once, and no more."""

import asyncio
import functools
import math
from collections import OrderedDict
from collections.abc import Callable, Coroutine, Generator
from contextlib import contextmanager
from typing import Final, Literal, Protocol, final, overload

type Key = str | Callable[..., str | int | None]
"""Whose place a request takes: the name of an argument of its endpoint, or a function of some."""

type MissingKeyPolicy = Literal["error", "skip"]
"""What to do with a request whose key names nobody: fail it, or let it by with no place."""


class HeldEndpoint(Protocol):
    """What [`ConcurrencyLimit.held`][paceapi.traffic.concurrency.ConcurrencyLimit.held] returns.

    It takes an endpoint, async or not, and gives back an async function
    that takes what the endpoint took.
    """

    @overload
    def __call__[**P, T](
        self, endpoint: Callable[P, Coroutine[object, object, T]], /
    ) -> Callable[P, Coroutine[object, object, T]]: ...
    @overload
    def __call__[**P, T](
        self, endpoint: Callable[P, T], /
    ) -> Callable[P, Coroutine[object, object, T]]: ...


@final
class Place:
    """A place among the requests in flight, held until it is let go.

    [`ConcurrencyLimit.take`][paceapi.traffic.concurrency.ConcurrencyLimit.take]
    gives one, and so does
    [`LoadShedder.admit`][paceapi.traffic.shed.LoadShedder.admit]. Let it
    go in a `finally`, so that it is let go however the work ends.
    """

    __slots__ = ("_let_go",)

    def __init__(self, let_go: Callable[[], None] | None) -> None:
        self._let_go = let_go

    def release(self) -> None:
        """Let the place go. Letting it go a second time does nothing."""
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
    """Allow only so many requests in flight at once.

    ```python
    reports = ConcurrencyLimit(10, wait=0.5)

    place = await reports.take()
    if place is None:
        # Busy: all ten places are held, and none came free in half a second.
        raise ConcurrencyLimitExceeded(reports)
    try:
        ...  # the work
    finally:
        place.release()
    ```

    A rate limit says how often. This says how many at the same moment,
    which is what protects something with only so much room: a pool of
    database connections, a slow service behind your app, the process's
    own memory.

    With a key each caller has places of their own:
    `await limit.take("user:42")`. Nothing is remembered of a key that
    nobody holds a place for or waits on, so the keys cost nothing to keep.

    The places are this process's own. With several worker processes each
    has its own, so a limit of ten allows ten in each.

    Args:
        limit: How many places there are, for each key. At least 1.
        wait: How many seconds a request waits for a place when all are
            held. Whoever waits is given the next place that is let go, in
            the order they came. With 0, the default, nobody waits.
            Nothing bounds how many may wait at once, only how long each
            does: keep it short, and leave the number of requests a
            process holds open to what serves it.
        retry_after: How many seconds a request that got no place is told
            to wait before it tries again.
        enabled: Whether to limit at all. When false everyone is given a
            place, and nothing is counted. It can be changed at any time,
            as `limit.enabled = False`.

    Raises:
        TypeError: If an option is of the wrong kind.
        ValueError: If `limit` is less than 1, `wait` is less than zero or
            not finite, or `retry_after` is not more than zero and finite.

    Attributes:
        limit: How many places there are, for each key.
        wait: How many seconds a request waits for a place.
        retry_after: How many seconds a request that got no place is told
            to wait.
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
        """How many places are held at this moment, by everyone together."""
        return self._in_flight

    @property
    def enabled(self) -> bool:
        """Whether the limit is limiting at this moment.

        False while it is switched off, and inside a
        [`disabled`][paceapi.traffic.concurrency.ConcurrencyLimit.disabled]
        block. Setting it inside such a block takes effect when the block
        is over.
        """
        return self._on and not self._blocks

    @enabled.setter
    def enabled(self, enabled: bool) -> None:
        self._on = _yes_or_no(enabled)

    @contextmanager
    def disabled(self) -> Generator[None, None, None]:
        """Switch the limit off for the length of a `with` block.

        Meant for tests that are not about it. The limit is off for the
        whole process, and not only for the task that opened the block.
        Blocks can be nested and can overlap, and the limit is on again
        when the last of them is over, if it was on before.
        """
        self._blocks += 1
        try:
            yield
        finally:
            self._blocks -= 1

    def held(
        self, *, key: Key | None = None, on_missing_key: MissingKeyPolicy = "error"
    ) -> HeldEndpoint:
        """Hold a place for each request to an endpoint.

        ```python
        @app.get("/reports/{month}")
        @reports.held()
        async def report(month: str) -> Report: ...
        ```

        It goes on the endpoint itself, under the route decorator. A place
        is taken before the endpoint is called, and a request there is no
        place for is answered 503 with `Retry-After`, as a
        [`ConcurrencyLimitExceeded`][paceapi.traffic.exceeded.ConcurrencyLimitExceeded].

        The place is let go when the work is over. For an endpoint that
        returns a `Response`, that is when the response has been sent: the
        last piece of a streamed one, a background task that goes with it,
        or the client going away. For one that returns a value, which
        FastAPI makes a response of afterwards, it is when the endpoint
        returns. A response that is never sent, because something after
        the endpoint failed or answered in its place, lets its place go no
        later than the end of the request. That is the end of the task the
        endpoint was called in, which Starlette and FastAPI send the
        response in as well: code of your own that calls a decorated
        endpoint in a task of its own, and sends what it returns from
        another, has the place only until that task is over.

        An endpoint that is not `async` is run in a thread, as FastAPI
        runs it. What FastAPI does with its result afterwards, checking it
        against a response model for one, then happens on the event loop
        and not in that thread.

        Under a decorator that answers without calling the endpoint, as
        [`Namespace.response`][paceapi.cache.namespace.Namespace.response]
        does on a hit, a request that is answered that way takes no place.

        Args:
            key: Whose place a request takes, where each caller has places
                of their own: the name of an argument of the endpoint, or
                a function of some, giving text or a whole number.
            on_missing_key: What to do with a request the key gives `None`
                or blank text for, which is about nobody. `"error"` fails
                it with [`MissingKeyError`][paceapi.errors.MissingKeyError],
                so that a key which names nobody cannot switch the limit
                off unnoticed. `"skip"` lets it by, with no place taken.

        Returns:
            A decorator for an endpoint, async or not. What it gives back
            is async.

        Raises:
            TypeError: If `key` is neither a name nor a function; and, when
                the endpoint is decorated, if `key` names something that is
                not one of its arguments, or the endpoint yields its
                response or is a WebSocket endpoint.
            ValueError: If `on_missing_key` is not a known choice.
        """
        from paceapi.integrations import _places  # noqa: PLC0415 - only this needs a response

        return _places.held(self, key=key, on_missing_key=on_missing_key)

    async def take(self, key: str | None = None) -> Place | None:
        """Take a place, waiting for one if the limit says to.

        Args:
            key: Whose place it is, where each caller has places of their
                own. `None` is the places that are nobody's in particular.

        Returns:
            The place, to let go when the work is done, or `None` if all
            were held and none came free in time.

        Raises:
            TypeError: If the key is neither text nor `None`.
        """
        _text_or_none(key)
        if not self.enabled:
            return Place(None)  # holds nothing, and letting it go frees nothing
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

    def _place(self, key: str | None, pool: _Pool) -> Place:
        return Place(functools.partial(self._let_go, key, pool))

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
