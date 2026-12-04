"""Counting a limiter's decisions and store failures with OpenTelemetry."""

import importlib
import importlib.abc
import logging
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
from opentelemetry.trace import use_span

import paceapi
from paceapi import Decision, FixedWindow, Limiter, Meter, Rate
from paceapi.integrations.otel import OTelObserver
from paceapi.observe import DecisionEvent, StoreErrorEvent
from paceapi.stores.limiting import Bucket
from paceapi.testing import FrozenClock

pytestmark = pytest.mark.anyio

CALLER = "user:secret-42"
DECISIONS = "paceapi.rate_limit.decisions"
ERRORS = "paceapi.rate_limit.store.errors"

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
        # Unless a test is about a store being left alone, every call reaches it.
        store_cooldown=1.0 if options.get("left_alone") else None,
    )
    return limiter, reader


def points(reader: InMemoryMetricReader) -> dict[str, list[Point]]:
    """Every data point of a counter that the reader has, by the name of its instrument."""
    found: dict[str, list[Point]] = {}
    data = reader.get_metrics_data()
    for resource in data.resource_metrics if data is not None else ():
        for scope in resource.scope_metrics:
            assert scope.scope.name == "paceapi"
            for metric in scope.metrics:
                for point in metric.data.data_points:
                    if not isinstance(point, NumberDataPoint):
                        continue  # the histogram, which test_otel_duration.py reads
                    attributes: dict[str, object] = {**(point.attributes or {})}
                    found.setdefault(metric.name, []).append((attributes, point.value))
    return found


def count(found: Sequence[Point], **attributes: object) -> int | float:
    """The total of the points whose attributes include these."""
    return sum(
        value
        for have, value in found
        if all(
            have.get(f"paceapi.rate_limit.{name}") == wanted for name, wanted in attributes.items()
        )
    )


async def test_decisions_are_counted_by_scope_rate_and_outcome() -> None:
    limiter, reader = watched()
    for _ in range(3):
        await limiter.hit(CALLER, "2/minute", scope="search")
    await limiter.hit(CALLER, "5/hour", scope="export")
    decisions = points(reader)[DECISIONS]
    assert count(decisions, scope="search", rate="2/60s", result="allowed", kind="count") == 2
    assert count(decisions, scope="search", rate="2/60s", result="denied", kind="count") == 1
    assert count(decisions, scope="export", rate="5/3600s", result="allowed", kind="count") == 1
    assert count(decisions) == 4
    assert set(decisions[0][0]) == {
        "paceapi.rate_limit.scope",
        "paceapi.rate_limit.rate",
        "paceapi.rate_limit.result",
        "paceapi.rate_limit.kind",
    }


async def test_a_count_with_no_scope_has_no_scope_attribute() -> None:
    limiter, reader = watched()
    await limiter.hit(CALLER, "5/minute")
    [(attributes, _)] = points(reader)[DECISIONS]
    assert "paceapi.rate_limit.scope" not in attributes


async def test_a_look_and_a_charge_are_told_apart_from_a_request() -> None:
    limiter, reader = watched()
    meter = Meter(limiter, CALLER, "2/minute", scope="chat")
    await meter.hit(0)  # a look
    await meter.charge(5)  # work already done, counted though it does not fit
    await meter.charge(0)  # nothing to count, forced or not: a look as well
    decisions = points(reader)[DECISIONS]
    assert count(decisions, kind="look", result="allowed") == 1
    assert count(decisions, kind="charge", result="denied") == 1
    assert count(decisions, kind="look", result="denied") == 1  # in debt by then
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
    outcome = "deny" if deny else "allow"
    told = {
        "paceapi.rate_limit.store.outcome": outcome,
        "paceapi.rate_limit.store.asked": True,
        "error.type": "ConnectionError",
    }
    assert found[ERRORS] == [(told, 2)]
    # The store never answered, so there was no decision to count.
    assert DECISIONS not in found


class StoreDownError(Exception):
    """An error of a store's own, as a Redis client's are."""


class OwnErrorStore:
    """A store that fails with an error class of its own."""

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        raise StoreDownError


async def test_an_error_is_named_by_its_class_in_full_unless_it_is_built_in() -> None:
    # A Redis client's TimeoutError and Python's own are different failures with one name.
    reader = InMemoryMetricReader()
    observer = OTelObserver(meter_provider=MeterProvider(metric_readers=[reader]))
    limiter = Limiter(OwnErrorStore(), observers=[observer], store_cooldown=None)
    await limiter.hit(CALLER, "2/minute")
    [(attributes, _)] = points(reader)[ERRORS]
    assert attributes["error.type"] == f"{__name__}.StoreDownError"


async def test_requests_that_go_past_a_store_left_alone_are_counted_as_not_asking_it() -> None:
    # After a few failures in a row a store is left alone for a moment, and requests are
    # answered by the policy without asking it. Each says so: every request an outage
    # touched is counted, and the calls that failed can be told from the rest.
    limiter, reader = watched(store=ExplodingStore(), left_alone=True)
    for _ in range(50):
        await limiter.hit(CALLER, "2/minute", scope="search")
    found = points(reader)
    asked = {
        attributes["paceapi.rate_limit.store.asked"]: number for attributes, number in found[ERRORS]
    }
    assert asked[True] + asked[False] == 50
    assert 3 <= asked[True] < 50
    assert DECISIONS not in found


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
    with tracer.start_as_current_span("looked at, in debt"):
        await limiter.hit(CALLER, "1/minute", scope="search", cost=0)
    by_name = {span.name: dict(span.attributes or {}) for span in exporter.get_finished_spans()}
    assert by_name == {
        "let in": {},
        "turned away": {
            "paceapi.rate_limit.result": "denied",
            "paceapi.rate_limit.scope": "search",
            "paceapi.rate_limit.rate": "1/60s",
        },
        "charged": {},  # over the limit, and counted all the same: nobody was turned away
        "looked at, in debt": {},  # a look is not a request
    }


async def test_a_span_that_has_ended_is_left_alone(caplog: pytest.LogCaptureFixture) -> None:
    # A task that outlives its request still has the request's span as its current one.
    # OpenTelemetry warns about every attribute set on a span that has ended.
    limiter, _ = watched()
    tracing = TracerProvider()
    span = tracing.get_tracer("test").start_span("request")
    with use_span(span, end_on_exit=False), caplog.at_level(logging.WARNING):
        span.end()
        for _ in range(3):
            await limiter.hit(CALLER, "1/minute", scope="search")
    assert caplog.records == []


def test_the_instruments_say_what_they_count() -> None:
    reader = InMemoryMetricReader()
    observer = OTelObserver(meter_provider=MeterProvider(metric_readers=[reader]))
    decision = Decision(
        allowed=True, rate=Rate(1, 60.0), remaining=0, reset_after=0.0, retry_after=0.0
    )
    observer.on_decision(DecisionEvent(CALLER, "search", 1, decision))
    observer.on_store_error(StoreErrorEvent(ConnectionError("down"), "allow"))
    data = reader.get_metrics_data()
    assert data is not None
    [scope] = data.resource_metrics[0].scope_metrics
    assert (scope.scope.name, scope.scope.version) == ("paceapi", paceapi.__version__)
    described = {metric.name: (metric.unit, metric.description) for metric in scope.metrics}
    assert described == {
        DECISIONS: ("{decision}", "Decisions a rate limiter made."),
        ERRORS: ("{error}", "Times a rate limiter's store did not count, because it has failed."),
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


async def test_the_rate_can_be_left_off_what_is_recorded() -> None:
    # Where every customer has a rate of their own, the attribute has as many values as
    # there are customers, and a metric with a series for each grows without end.
    reader = InMemoryMetricReader()
    observer = OTelObserver(meter_provider=MeterProvider(metric_readers=[reader]), rate=False)
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow(), observers=[observer])
    exporter = InMemorySpanExporter()
    tracing = TracerProvider()
    tracing.add_span_processor(SimpleSpanProcessor(exporter))
    with tracing.get_tracer("test").start_as_current_span("turned away"):
        for _ in range(3):
            await limiter.hit(CALLER, "2/minute", scope="search")
    found = points(reader)[DECISIONS]
    assert sorted(found, key=lambda point: str(point[0])) == [
        (
            {
                "paceapi.rate_limit.scope": "search",
                "paceapi.rate_limit.result": "allowed",
                "paceapi.rate_limit.kind": "count",
            },
            2,
        ),
        (
            {
                "paceapi.rate_limit.scope": "search",
                "paceapi.rate_limit.result": "denied",
                "paceapi.rate_limit.kind": "count",
            },
            1,
        ),
    ]
    (span,) = exporter.get_finished_spans()
    assert dict(span.attributes or {}) == {
        "paceapi.rate_limit.result": "denied",
        "paceapi.rate_limit.scope": "search",
    }


@pytest.mark.parametrize("rate", [None, 1, "no"])
def test_whether_the_rate_is_recorded_is_true_or_false(rate: object) -> None:
    with pytest.raises(TypeError, match=r"rate must be True or False; got "):
        OTelObserver(rate=rate)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - what a typo gives
