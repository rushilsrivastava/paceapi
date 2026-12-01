"""OpenTelemetry integration: a limiter's decisions and store failures as metrics.

This module needs OpenTelemetry's API, which a recent FastAPI installs and
`pip install "paceapi[otel]"` installs otherwise. Nothing else in paceapi
imports it.
"""

from typing import final

from paceapi import __version__
from paceapi.observe import DecisionEvent, StoreErrorEvent

try:
    from opentelemetry.metrics import MeterProvider, get_meter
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


@final
class OTelObserver:
    """Count a limiter's decisions and store failures with OpenTelemetry.

    ```python
    limiter = Limiter(observers=[OTelObserver()])
    ```

    It needs only OpenTelemetry's API. Until your app sets up an SDK and an
    exporter, as it would for any other instrumentation, it counts nothing
    and costs next to nothing.

    Two counters are kept:

    - `paceapi.ratelimit.decisions`, with the attributes `paceapi.scope`,
      `paceapi.rate`, `paceapi.allowed` and `paceapi.kind`. The kind is
      `"count"` for a request counted on its way in, `"look"` for a cost of
      zero, which counts nothing, and `"charge"` for a cost counted whether
      or not it fitted. Requests turned away are those of kind `"count"`
      that were not allowed.
    - `paceapi.store.errors`, with the attributes `paceapi.outcome`, which is
      what became of the request, and `error.type`.

    A request that was turned away also marks the span it happened in, if
    there is one, with `paceapi.ratelimit.denied`, `paceapi.scope` and
    `paceapi.rate`.

    Who the caller was is never an attribute: a metric with a series for
    each caller is one that grows without end. The scope is, so keep to
    scopes that are few, as route names are.

    Args:
        meter_provider: Where the counters are made. `None` uses the one
            your app set up for the whole process.
    """

    def __init__(self, meter_provider: MeterProvider | None = None) -> None:
        meter = get_meter("paceapi", __version__, meter_provider=meter_provider)
        self._decisions = meter.create_counter(
            "paceapi.ratelimit.decisions",
            unit="{decision}",
            description="Decisions a rate limiter made, by scope, rate, outcome and kind.",
        )
        self._errors = meter.create_counter(
            "paceapi.store.errors",
            unit="{error}",
            description="Failures of a limiter's store, by what became of the request.",
        )

    def on_decision(self, event: DecisionEvent) -> None:
        """Count a decision, and mark the current span if a request was turned away."""
        decision = event.decision
        kind = "look" if event.cost == 0 else "charge" if event.forced else "count"
        where = {"paceapi.scope": event.scope, "paceapi.rate": str(decision.rate)}
        self._decisions.add(1, {**where, "paceapi.allowed": decision.allowed, "paceapi.kind": kind})
        if kind == "count" and not decision.allowed:
            # A span that is not being recorded takes this and keeps nothing.
            get_current_span().set_attributes({"paceapi.ratelimit.denied": True, **where})

    def on_store_error(self, event: StoreErrorEvent) -> None:
        """Count a store failure."""
        self._errors.add(
            1, {"paceapi.outcome": event.outcome, "error.type": type(event.error).__name__}
        )
