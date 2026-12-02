"""So many requests in flight at once, and no more."""

import asyncio
import contextlib
import functools
import math
from collections import deque
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Final, final


@final
class Place:
    """A place among the requests in flight, held until it is let go.

    [`ConcurrencyLimit.take`][paceapi.traffic.concurrency.ConcurrencyLimit.take]
    gives one. Let it go in a `finally`, so that it is let go however the
    work ends.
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
        self.waiting: deque[asyncio.Future[None]] = deque()


@final
class ConcurrencyLimit:
    """Allow only so many requests in flight at once.

    ```python
    reports = ConcurrencyLimit(10, wait=0.5)

    place = await reports.take()
    if place is None:
        ...  # busy: all ten places are held, and none came free in half a second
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
        retry_after: How many seconds a request that got no place is told
            to wait before it tries again.
        enabled: Whether to limit at all. When false everyone is given a
            place, and nothing is counted.

    Raises:
        TypeError: If an option is of the wrong kind.
        ValueError: If `limit` is less than 1, `wait` is less than zero or
            not finite, or `retry_after` is not more than zero and finite.

    Attributes:
        limit: How many places there are, for each key.
        wait: How many seconds a request waits for a place.
        retry_after: How many seconds a request that got no place is told
            to wait.
        enabled: Whether the limit is limiting. It can be changed at any time.
    """

    def __init__(
        self, limit: int, *, wait: float = 0.0, retry_after: float = 1.0, enabled: bool = True
    ) -> None:
        self.limit: Final = _at_least_one(limit)
        self.wait: Final = _seconds("wait", wait, least="zero or more")
        self.retry_after: Final = _seconds("retry_after", retry_after, least="more than zero")
        self.enabled: bool = _yes_or_no(enabled)
        self._pools: dict[str | None, _Pool] = {}
        self._in_flight = 0

    def __repr__(self) -> str:
        wait = f", wait={self.wait:g}" if self.wait else ""
        return f"ConcurrencyLimit({self.limit}{wait})"

    @property
    def in_flight(self) -> int:
        """How many places are held at this moment, by everyone together."""
        return self._in_flight

    @contextmanager
    def disabled(self) -> Generator[None, None, None]:
        """Switch the limit off for the length of a `with` block.

        Meant for tests that are not about it. The earlier setting is
        restored afterwards, even if the block raises.
        """
        before = self.enabled
        self.enabled = False
        try:
            yield
        finally:
            self.enabled = before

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
        pool.waiting.append(turn)
        try:
            async with asyncio.timeout(self.wait):
                await turn
        except TimeoutError:
            if _handed(turn):
                return self._place(key, pool)  # in the same moment as the wait ran out
            self._left(key, pool, turn)
            return None
        except asyncio.CancelledError:
            if _handed(turn):
                # Theirs already, and nobody else knows it: it goes to whoever is next.
                self._let_go(key, pool)
            else:
                self._left(key, pool, turn)
            raise
        return self._place(key, pool)

    def _place(self, key: str | None, pool: _Pool) -> Place:
        return Place(functools.partial(self._let_go, key, pool))

    def _let_go(self, key: str | None, pool: _Pool) -> None:
        """Hand a place to whoever is next in line, or free it if nobody is."""
        while pool.waiting:
            turn = pool.waiting.popleft()
            if not turn.done():
                turn.set_result(None)  # theirs from now: never free in between
                return
        pool.held -= 1
        self._in_flight -= 1
        self._forget(key, pool)

    def _left(self, key: str | None, pool: _Pool, turn: "asyncio.Future[None]") -> None:
        """Take someone who stopped waiting out of the line."""
        with contextlib.suppress(ValueError):  # a place let go meanwhile has passed them over
            pool.waiting.remove(turn)
        self._forget(key, pool)

    def _forget(self, key: str | None, pool: _Pool) -> None:
        if not pool.held and not pool.waiting and self._pools.get(key) is pool:
            del self._pools[key]


def _handed(turn: "asyncio.Future[None]") -> bool:
    """Whether a place was handed to someone in line before they stopped waiting."""
    return turn.done() and not turn.cancelled()


def _at_least_one(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        msg = f"limit must be a whole number, at least 1; got {value!r}."
        raise ValueError(msg)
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
