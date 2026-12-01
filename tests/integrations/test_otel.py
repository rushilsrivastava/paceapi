"""Counting a limiter's decisions and store failures with OpenTelemetry."""

import importlib
import importlib.abc
import sys
from collections.abc import Sequence
from importlib.machinery import ModuleSpec
from types import ModuleType

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from paceapi import Decision, FixedWindow, Limiter, Meter
from paceapi.integrations.otel import OTelObserver
from paceapi.stores.limiting import Bucket
from paceapi.testing import FrozenClock

pytestmark = pytest.mark.anyio

CALLER = "user:secret-42"

type Point = tuple[dict[str, object], int | float]
"""One data point: its attributes and its value."""


def watched(**options: object) -> tuple[Limiter, InMemoryMetricReader]:
    """A limiter whose decisions are counted into a reader the test can look at."""
    reader = InMemoryMetricReader()
    observer = OTelObserver(meter_provider=MeterProvider(metric_readers=[reader]))
    store = options.get("store")
    limiter = Limiter(
        store if isinstance(store, ExplodingStore) else None,
        clock=FrozenClock(),
        algorithm=FixedWindow(),
        observers=[observer],
        on_store_error="deny" if options.get("deny") else "allow",
        store_cooldown=None,
    )
    return limiter, reader


def points(reader: InMemoryMetricReader) -> dict[str, list[Point]]:
    """Every data point the reader has, by the name of its instrument."""
    found: dict[str, list[Point]] = {}
    data = reader.get_metrics_data()
    for resource in data.resource_metrics if data is not None else ():
        for scope in resource.scope_metrics:
            assert scope.scope.name == "paceapi"
            for metric in scope.metrics:
                for point in metric.data.data_points:
                    assert isinstance(point, NumberDataPoint)  # every instrument is a counter
                    attributes: dict[str, object] = {**(point.attributes or {})}
                    found.setdefault(metric.name, []).append((attributes, point.value))
    return found


def count(found: Sequence[Point], **attributes: object) -> int | float:
    """The total of the points whose attributes include these."""
    return sum(
        value
        for have, value in found
        if all(have.get(f"paceapi.{name}") == wanted for name, wanted in attributes.items())
    )


async def test_decisions_are_counted_by_scope_rate_and_outcome() -> None:
    limiter, reader = watched()
    for _ in range(3):
        await limiter.hit(CALLER, "2/minute", scope="search")
    await limiter.hit(CALLER, "5/hour", scope="export")
    decisions = points(reader)["paceapi.ratelimit.decisions"]
    assert count(decisions, scope="search", rate="2/60s", allowed=True, kind="count") == 2
    assert count(decisions, scope="search", rate="2/60s", allowed=False, kind="count") == 1
    assert count(decisions, scope="export", rate="5/3600s", allowed=True, kind="count") == 1
    assert count(decisions) == 4


async def test_a_look_and_a_charge_are_told_apart_from_a_request() -> None:
    limiter, reader = watched()
    meter = Meter(limiter, CALLER, "2/minute", scope="chat")
    await meter.take(0)  # a look
    await meter.charge(5)  # work already done, counted though it does not fit
    decisions = points(reader)["paceapi.ratelimit.decisions"]
    assert count(decisions, kind="look", allowed=True) == 1
    assert count(decisions, kind="charge", allowed=False) == 1
    # Nobody was turned away, and nothing says anybody was.
    assert count(decisions, kind="count") == 0


class ExplodingStore:
    """A store that fails every call."""

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        msg = "store is down"
        raise ConnectionError(msg)


@pytest.mark.parametrize("deny", [False, True], ids=["allow", "deny"])
async def test_a_store_failure_is_counted_by_what_became_of_the_request(*, deny: bool) -> None:
    limiter, reader = watched(store=ExplodingStore(), deny=deny)
    for _ in range(2):
        await limiter.hit(CALLER, "2/minute", scope="search")
    found = points(reader)
    assert found["paceapi.store.errors"] == [
        ({"paceapi.outcome": "deny" if deny else "allow", "error.type": "ConnectionError"}, 2)
    ]
    # The store never answered, so there was no decision to count.
    assert "paceapi.ratelimit.decisions" not in found


async def test_the_caller_is_never_an_attribute() -> None:
    limiter, reader = watched()
    exporter = InMemorySpanExporter()
    tracing = TracerProvider()
    tracing.add_span_processor(SimpleSpanProcessor(exporter))
    with tracing.get_tracer("test").start_as_current_span("request"):
        for _ in range(3):
            await limiter.hit(CALLER, "2/minute", scope="search")
    on_spans = [dict(span.attributes or {}) for span in exporter.get_finished_spans()]
    everything = repr(points(reader)) + repr(on_spans)
    assert "search" in everything
    assert "secret-42" not in everything


async def test_a_request_turned_away_marks_the_span_it_happened_in() -> None:
    limiter, _ = watched()
    exporter = InMemorySpanExporter()
    tracing = TracerProvider()
    tracing.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = tracing.get_tracer("test")
    with tracer.start_as_current_span("let in"):
        await limiter.hit(CALLER, "1/minute", scope="search")
    with tracer.start_as_current_span("turned away"):
        await limiter.hit(CALLER, "1/minute", scope="search")
    with tracer.start_as_current_span("charged"):
        await limiter.hit(CALLER, "1/minute", scope="search", cost=3, force=True)
    by_name = {span.name: dict(span.attributes or {}) for span in exporter.get_finished_spans()}
    assert by_name == {
        "let in": {},
        "turned away": {
            "paceapi.ratelimit.denied": True,
            "paceapi.scope": "search",
            "paceapi.rate": "1/60s",
        },
        "charged": {},  # over the limit, and counted all the same: nobody was turned away
    }


async def test_without_an_sdk_set_up_nothing_is_counted_and_nothing_fails() -> None:
    limiter = Limiter(clock=FrozenClock(), observers=[OTelObserver()])
    decisions = [await limiter.hit(CALLER, "1/minute") for _ in range(2)]
    assert [decision.allowed for decision in decisions] == [True, False]


class Refusing(importlib.abc.MetaPathFinder):
    """Makes importing OpenTelemetry fail the way it does when a module cannot be found."""

    def __init__(self, missing: str) -> None:
        self._missing = missing

    def find_spec(
        self, fullname: str, path: Sequence[str] | None, target: ModuleType | None = None
    ) -> ModuleSpec | None:
        if fullname.split(".", maxsplit=1)[0] == "opentelemetry":
            msg = f"No module named {self._missing!r}"
            raise ModuleNotFoundError(msg, name=self._missing)
        return None


def without(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    """Import the observer afresh, with OpenTelemetry failing to import for want of `missing`."""
    for name in list(sys.modules):
        if name == "paceapi.integrations.otel" or name.split(".")[0] == "opentelemetry":
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(sys, "meta_path", [Refusing(missing), *sys.meta_path])
    importlib.import_module("paceapi.integrations.otel")


# Other packages share the name `opentelemetry`, so the API can be missing while the name
# is there: an exporter installed by itself, for one.
@pytest.mark.parametrize("missing", ["opentelemetry", "opentelemetry.metrics"])
def test_without_opentelemetrys_api_the_import_says_what_to_install(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    with pytest.raises(ImportError, match=r"pip install 'paceapi\[otel\]'"):
        without(monkeypatch, missing)


def test_an_opentelemetry_missing_one_of_its_own_dependencies_says_which(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ModuleNotFoundError, match="typing_extensions"):
        without(monkeypatch, "typing_extensions")
