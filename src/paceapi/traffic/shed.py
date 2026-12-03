"""Load shedding: reject lower-priority requests while a process is overloaded."""

import math
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from typing import Final, cast, final

from paceapi.traffic._lag import Lag
from paceapi.traffic.concurrency import Slot


@final
class LoadShedder:
    """Reject lower-priority requests while a process is overloaded.

    ```python
    shedder = LoadShedder({"anonymous": 0.5, "free": 0.8}, max_in_flight=200, max_lag=0.25)

    slot = shedder.admit("anonymous")
    if slot is None:
        # Shed: the process is at half of its capacity, or more.
        raise Overloaded(shedder)
    try:
        ...  # the work
    finally:
        slot.release()
    ```

    Load is a single number: the in-flight requests divided by
    `max_in_flight`, or the event-loop lag divided by `max_lag`, whichever
    is greater. Each class is shed once load reaches its threshold: above,
    `"anonymous"` at 0.5 and `"free"` at 0.8. A request whose class is not
    listed is never shed, so the highest-priority requests are still
    served while the rest are rejected.

    A [`ConcurrencyLimit`][paceapi.traffic.concurrency.ConcurrencyLimit]
    protects one finite resource and treats every request alike. A load
    shedder protects the process and selects which requests to reject.

    The in-flight count and the lag are local to the process.

    Args:
        priorities: The sheddable classes, each mapped to the load
            threshold at which it is shed: greater than 0 and at most 1.
        max_in_flight: The number of in-flight requests at which the
            process is at full capacity.
        max_lag: The event-loop lag, in seconds, at which the process is
            at full capacity. Lag is measured only while requests arrive,
            and not at all unless this is set. A healthy loop measures a
            few milliseconds, so a value below about 0.01 is noise. It
            requires a continuously running event loop, such as a
            server's: under an adapter that runs the loop one request at
            a time, the time between requests reads as lag, so use
            `max_in_flight` instead.
        retry_after: How many seconds a shed request is asked to wait
            before retrying.
        enabled: Whether shedding is active. When false, every request is
            admitted and nothing is counted. It can be changed at any
            time with `shedder.enabled = False`.

    Raises:
        TypeError: If an option has the wrong type, or neither
            `max_in_flight` nor `max_lag` is given.
        ValueError: If `priorities` is empty, a threshold is not greater
            than 0 and at most 1, `max_in_flight` is less than 1, or a
            duration is not positive and finite.

    Attributes:
        retry_after: How many seconds a shed request is asked to wait.
    """

    def __init__(
        self,
        priorities: Mapping[str, float],
        *,
        max_in_flight: int | None = None,
        max_lag: float | None = None,
        retry_after: float = 1.0,
        enabled: bool = True,
    ) -> None:
        self._shares = _shares(priorities)
        self._full = None if max_in_flight is None else _at_least_one(max_in_flight)
        self._late = None if max_lag is None else _seconds("max_lag", max_lag)
        if self._full is None and self._late is None:
            msg = (
                "Give max_in_flight, max_lag or both: with neither there is nothing to tell "
                "load by."
            )
            raise TypeError(msg)
        self.retry_after: Final = _seconds("retry_after", retry_after)
        self._lag = None if self._late is None else Lag()
        self._on = _yes_or_no(enabled)
        self._blocks = 0
        self._in_flight = 0

    def __repr__(self) -> str:
        full = "" if self._full is None else f", max_in_flight={self._full}"
        late = "" if self._late is None else f", max_lag={self._late:g}"
        return f"LoadShedder({self._shares!r}{full}{late})"

    @property
    def in_flight(self) -> int:
        """The number of admitted requests that are still in flight."""
        return self._in_flight

    @property
    def load(self) -> float:
        """The current load of the process, where 1.0 is full capacity.

        It can exceed 1.0, when more requests are in flight than
        `max_in_flight`. It can be read from another thread, as a metrics
        exporter does: the lag is then the larger of the value the event
        loop last measured and how overdue its next measurement is.
        """
        by_count = 0.0 if self._full is None else self._in_flight / self._full
        by_lag = 0.0 if self._lag is None or self._late is None else self._lag.read() / self._late
        return max(by_count, by_lag)

    @property
    def enabled(self) -> bool:
        """Whether shedding is currently active.

        False while shedding is switched off, and inside a
        [`disabled`][paceapi.traffic.shed.LoadShedder.disabled] block.
        Setting it inside such a block takes effect when the block exits.
        """
        return self._on and not self._blocks

    @enabled.setter
    def enabled(self, enabled: bool) -> None:
        self._on = _yes_or_no(enabled)

    @contextmanager
    def disabled(self) -> Generator[None, None, None]:
        """Disable shedding for the duration of a `with` block.

        Intended for tests that do not exercise shedding. Shedding is
        disabled for every task in the process, not only for the one that opened
        the block. Blocks can be nested and can overlap.
        """
        self._blocks += 1
        try:
            yield
        finally:
            self._blocks -= 1

    def admit(self, priority: str | None = None) -> Slot | None:
        """Admit a request, unless its class is being shed.

        Args:
            priority: The request's class. A class that is not listed in
                `priorities`, including `None`, is always admitted.

        Returns:
            The request's in-flight slot, to release when the work is
            done, or `None` if the request is shed.

        Raises:
            TypeError: If the class is neither a `str` nor `None`.
        """
        if priority is not None and not isinstance(cast("object", priority), str):
            msg = f"A class must be text or None; got {priority!r}."
            raise TypeError(msg)
        if not self.enabled:
            return Slot(None)  # holds nothing, and letting it go frees nothing
        # Read for every request, whatever its class: the lag is measured while
        # anyone asks, and requests that are never turned away are requests too.
        load = self.load
        share = None if priority is None else self._shares.get(priority)
        if share is not None and load >= share:
            return None
        self._in_flight += 1
        return Slot(self._over)

    def _over(self) -> None:
        self._in_flight -= 1


def _shares(priorities: object) -> dict[str, float]:
    described = (
        "priorities must be a mapping of a class's name to the share of load at which it is "
        f"turned away, more than 0 and no more than 1; got {priorities!r}."
    )
    if not isinstance(priorities, Mapping):
        raise TypeError(described)
    given = cast("Mapping[object, object]", priorities)
    if not given:
        msg = "priorities must name at least one class that can be turned away."
        raise ValueError(msg)
    shares: dict[str, float] = {}
    for name, share in given.items():
        if not isinstance(name, str):
            raise TypeError(described)
        if isinstance(share, bool) or not isinstance(share, (int, float)):
            raise TypeError(described)
        if not 0 < share <= 1:
            raise ValueError(described)
        shares[name] = float(share)
    return shares


def _at_least_one(value: object) -> int:
    described = f"max_in_flight must be a whole number, at least 1; got {value!r}."
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(described)
    if value < 1:
        raise ValueError(described)
    return value


def _seconds(name: str, value: object) -> float:
    described = f"{name} must be a number of seconds, more than zero and finite; got {value!r}."
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(described)
    if not (value > 0 and math.isfinite(value)):
        raise ValueError(described)
    return float(value)


def _yes_or_no(value: object) -> bool:
    if not isinstance(value, bool):
        msg = f"enabled must be True or False; got {value!r}."
        raise TypeError(msg)
    return value
