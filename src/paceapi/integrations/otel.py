"""OpenTelemetry integration: a limiter's decisions and store errors as metrics.

This module requires the OpenTelemetry API, which a recent FastAPI
installs and `pip install "paceapi[otel]"` installs otherwise. Nothing
else in paceapi imports it.
"""

from typing import Final, cast, final

from paceapi import __version__
from paceapi.observe import DecisionEvent, StoreErrorEvent

try:
    from opentelemetry.metrics import Histogram, Meter, MeterProvider, get_meter
    from opentelemetry.trace import get_current_span
except ModuleNotFoundError as _error:
    # Several packages share the name `opentelemetry`, so the API can be missing
    # while the name is there. Anything else that is missing is not ours to explain.
    if (_error.name or "").partition(".")[0] != "opentelemetry":
        raise
    _needs_otel = (
        "OTelObserver needs OpenTelemetry's API. Install it with: pip install 'paceapi[otel]'"
    )
    raise ImportError(_needs_otel) from None


_BOUNDARIES: Final = (
    0.0005,
    0.001,
    0.0025,
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
)
"""Where the buckets of the store's latency end, in seconds: from half a millisecond up."""


def _duration(meter: Meter) -> Histogram:
    """The histogram of how long a store takes, with boundaries that suit one."""
    name, said = (
        "paceapi.rate_limit.store.duration",
        "How long a call to a rate limiter's store took.",
    )
    try:
        return meter.create_histogram(
            name, unit="s", description=said, explicit_bucket_boundaries_advisory=_BOUNDARIES
        )
    except TypeError:
        # Before OpenTelemetry 1.30 an instrument could not say which boundaries suit
        # it. The SDK's own are for milliseconds: there, a view sets them.
        return meter.create_histogram(name, unit="s", description=said)


@final
class OTelObserver:
    """Record a limiter's decisions and store errors as OpenTelemetry metrics.

    ```python
    limiter = Limiter(observers=[OTelObserver()])
    ```

    It requires only the OpenTelemetry API. Until your app configures an
    SDK and an exporter, before or after the observer is created, it
    records nothing and costs next to nothing. One observer can be shared
    by every limiter you have.

    It records two counters and a histogram:

    - `paceapi.rate_limit.decisions`, with the attributes
      `paceapi.rate_limit.scope` (omitted for a count with no scope),
      `paceapi.rate_limit.rate`,
      `paceapi.rate_limit.result` (`"allowed"` or `"denied"`) and
      `paceapi.rate_limit.kind`. The kind is `"count"` for a cost counted
      only if it fits, as for an inbound request, `"look"` for a cost of
      zero, which counts nothing, and `"charge"` for a cost counted
      whether or not it fits.
    - `paceapi.rate_limit.store.errors`, incremented each time a store
      did not count because it has failed, with the attributes
      `paceapi.rate_limit.store.outcome`, which is what happened to the
      request, `error.type`, and `paceapi.rate_limit.store.asked`. That
      attribute is false where the store was being bypassed and was not
      called: count the errors where it is true for the calls that
      failed. It is not a count of requests, because one request can call
      a limiter more than once.
    - `paceapi.rate_limit.store.duration`, a histogram of how long each
      store call took, in seconds, with `error.type` on a failed call. An
      in-memory store is not timed. The buckets span 0.5 ms to 5 s.
      Before OpenTelemetry 1.30 an instrument could not advise its own
      buckets, so configure them with a view of your own.

    A request rejected by a count (not by a zero-cost look) also sets
    attributes on the span it occurred in, if that span is recording:
    `paceapi.rate_limit.result`, and the scope and rate under the names
    above.

    The caller's key is never an attribute: a metric with a series for
    each caller has unbounded cardinality. The scope and the rate are
    attributes, so keep both to a few values. Where each customer has its
    own rate, the rate has as many values as there are customers: omit it
    with `rate=False`.

    Args:
        meter_provider: The provider the instruments are created from.
            `None` uses the one your app configured for the whole process.
        rate: Whether the rate is recorded as an attribute.

    Raises:
        TypeError: If `rate` is not `True` or `False`.
    """

    def __init__(self, meter_provider: MeterProvider | None = None, *, rate: bool = True) -> None:
        if not isinstance(cast("object", rate), bool):
            msg = f"rate must be True or False; got {rate!r}."
            raise TypeError(msg)
        self._rate = rate
        meter = get_meter("paceapi", __version__, meter_provider=meter_provider)
        self._decisions = meter.create_counter(
            "paceapi.rate_limit.decisions",
            unit="{decision}",
            description="Decisions a rate limiter made.",
        )
        self._errors = meter.create_counter(
            "paceapi.rate_limit.store.errors",
            unit="{error}",
            description="Times a rate limiter's store did not count, because it has failed.",
        )
        self._duration = _duration(meter)

    def on_decision(self, event: DecisionEvent) -> None:
        """Count a decision, and set attributes on the current span if a request was rejected."""
        decision = event.decision
        kind = "look" if event.cost == 0 else "charge" if event.forced else "count"
        told = {"paceapi.rate_limit.result": "allowed" if decision.allowed else "denied"}
        if event.scope is not None:
            told["paceapi.rate_limit.scope"] = event.scope
        if self._rate:
            told["paceapi.rate_limit.rate"] = str(decision.rate)
        self._decisions.add(1, {**told, "paceapi.rate_limit.kind": kind})
        if event.store_seconds is not None:
            self._duration.record(event.store_seconds)
        if kind == "count" and not decision.allowed:
            span = get_current_span()
            # A span that has ended, as the request's has for a task that
            # outlives it, would log a warning for every attribute.
            if span.is_recording():
                span.set_attributes(told)

    def on_store_error(self, event: StoreErrorEvent) -> None:
        """Count one store error: a time that a store did not count."""
        kind = type(event.error)
        # As OpenTelemetry names an exception: the class in full, but for a built-in.
        name = kind.__qualname__
        if kind.__module__ != "builtins":
            name = f"{kind.__module__}.{name}"
        told = {
            "paceapi.rate_limit.store.outcome": event.outcome,
            "paceapi.rate_limit.store.asked": event.asked,
            "error.type": name,
        }
        self._errors.add(1, told)
        if event.store_seconds is not None:
            self._duration.record(event.store_seconds, {"error.type": name})
