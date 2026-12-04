"""How long a limiter's store takes, as an OpenTelemetry histogram."""

import asyncio
import inspect
from collections.abc import Sequence

import pytest
from opentelemetry.metrics import Counter, Histogram, Meter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import HistogramDataPoint, InMemoryMetricReader

from paceapi import Decision, Limiter, MemoryStore
from paceapi.integrations.otel import OTelObserver
from paceapi.stores.limiting import Bucket, LimiterStore

pytestmark = pytest.mark.anyio

DURATION = "paceapi.rate_limit.store.duration"
BOUNDARIES = (0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0)
A_WHILE = 0.01


class Slow:
    """A store that takes a while over each call, and then answers or fails."""

    def __init__(self, *, fails: bool = False) -> None:
        self.inner = MemoryStore()
        self.fails = fails

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        await asyncio.sleep(A_WHILE)
        if self.fails:
            msg = "store is down"
            raise ConnectionError(msg)
        return await self.inner.apply(buckets, cost=cost, force=force, now=now)


def watched(store: LimiterStore | None) -> tuple[Limiter, InMemoryMetricReader]:
    reader = InMemoryMetricReader()
    observer = OTelObserver(meter_provider=MeterProvider(metric_readers=[reader]))
    return Limiter(store, observers=[observer], store_cooldown=None), reader


def taken(reader: InMemoryMetricReader) -> list[HistogramDataPoint]:
    """The points of the histogram, one for each set of attributes."""
    data = reader.get_metrics_data()
    found: list[HistogramDataPoint] = []
    for resource in data.resource_metrics if data is not None else ():
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                if metric.name == DURATION:
                    assert (metric.unit, metric.description) == (
                        "s",
                        "How long a call to a rate limiter's store took.",
                    )
                    found += [
                        point
                        for point in metric.data.data_points
                        if isinstance(point, HistogramDataPoint)
                    ]
    return found


async def test_how_long_the_store_took_is_recorded_for_each_call() -> None:
    limiter, reader = watched(Slow())
    for _ in range(3):
        await limiter.hit("user:1", "5/minute")
    (point,) = taken(reader)
    assert point.count == 3
    assert 3 * A_WHILE * 0.9 <= point.sum < 3  # seconds, and not milliseconds
    assert dict(point.attributes or {}) == {}  # nothing that could say who called


async def test_a_call_that_failed_is_recorded_with_what_it_failed_with() -> None:
    limiter, reader = watched(Slow(fails=True))
    await limiter.hit("user:1", "5/minute")
    (point,) = taken(reader)
    assert point.count == 1
    assert point.sum >= A_WHILE * 0.9
    assert dict(point.attributes or {}) == {"error.type": "ConnectionError"}


async def test_a_store_in_memory_has_no_time_to_record() -> None:
    limiter, reader = watched(None)
    await limiter.hit("user:1", "5/minute")
    assert taken(reader) == []


async def test_the_histogram_says_which_boundaries_suit_a_store() -> None:
    # The SDK's own are for milliseconds. In seconds, every call would land in the first.
    limiter, reader = watched(Slow())
    await limiter.hit("user:1", "5/minute")
    (point,) = taken(reader)
    if (
        "explicit_bucket_boundaries_advisory"
        in inspect.signature(Meter.create_histogram).parameters
    ):
        assert tuple(point.explicit_bounds) == BOUNDARIES
    else:  # before OpenTelemetry 1.30 an instrument could not say: a view sets them
        assert tuple(point.explicit_bounds) != BOUNDARIES


class Before130:
    """A meter as OpenTelemetry had it before 1.30: a histogram cannot say its boundaries."""

    def __init__(self, inner: Meter) -> None:
        self.inner = inner
        self.made: list[str] = []

    def create_counter(self, name: str, unit: str = "", description: str = "") -> Counter:
        return self.inner.create_counter(name, unit, description)

    def create_histogram(self, name: str, unit: str = "", description: str = "") -> Histogram:
        self.made.append(name)
        return self.inner.create_histogram(name, unit, description)


class OldProvider:
    """A meter provider that gives such a meter."""

    def __init__(self, inner: MeterProvider) -> None:
        self.inner = inner
        self.meters: list[Before130] = []

    def get_meter(self, name: str, *more: object, **named: object) -> Before130:
        del more, named
        self.meters.append(Before130(self.inner.get_meter(name)))
        return self.meters[-1]


async def test_an_older_opentelemetry_gets_the_histogram_without_its_boundaries() -> None:
    reader = InMemoryMetricReader()
    provider = OldProvider(MeterProvider(metric_readers=[reader]))
    observer = OTelObserver(meter_provider=provider)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - a stand-in for an older release
    limiter = Limiter(Slow(), observers=[observer])
    await limiter.hit("user:1", "5/minute")
    assert provider.meters[0].made == [DURATION]
    (point,) = taken(reader)
    assert point.count == 1
