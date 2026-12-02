"""OpenTelemetry integration: a limiter's decisions and store failures as metrics.

This module needs OpenTelemetry's API, which a recent FastAPI installs and
`pip install "paceapi[otel]"` installs otherwise. Nothing else in paceapi
imports it.
"""

from typing import cast, final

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
    """Count a limiter's decisions and its store's failures with OpenTelemetry.

    ```python
    limiter = Limiter(observers=[OTelObserver()])
    ```

    It needs only OpenTelemetry's API. Until your app sets up an SDK and an
    exporter, before or after this is made, it counts nothing and costs next
    to nothing. One observer can be given to every limiter you have.

    Two counters are kept:

    - `paceapi.rate_limit.decisions`, with the attributes
      `paceapi.rate_limit.scope`, `paceapi.rate_limit.rate`,
      `paceapi.rate_limit.result` (`"allowed"` or `"denied"`) and
      `paceapi.rate_limit.kind`. The kind is `"count"` for a cost counted
      only if it fits, as a request is on its way in, `"look"` for a cost
      of zero, which counts nothing, and `"charge"` for a cost counted
      whether or not it fitted.
    - `paceapi.rate_limit.store.errors`, each time a store did not count
      because it has failed, with the attributes
      `paceapi.rate_limit.store.outcome`, which is what became of the
      request, `error.type`, and `paceapi.rate_limit.store.asked`. That
      one is false where the store was being left alone and was not
      asked: count those where it is true for the calls that failed. It
      is not a count of requests, which can ask a limiter more than once.

    A request that is turned away also marks the span it happened in, if
    one is being recorded, with `paceapi.rate_limit.result`, and the scope
    and rate under the names above.

    Who the caller was is never an attribute: a metric with a series for
    each caller is one that grows without end. The scope and the rate are,
    so keep both to a few values. Where the rate is each customer's own,
    it has as many values as there are customers: leave it off with
    `rate=False`.

    Args:
        meter_provider: Where the counters are made. `None` uses the one
            your app set up for the whole process.
        rate: Whether the rate is an attribute of what is recorded.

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

    def on_decision(self, event: DecisionEvent) -> None:
        """Count a decision, and mark the current span if a request was turned away."""
        decision = event.decision
        kind = "look" if event.cost == 0 else "charge" if event.forced else "count"
        told = {
            "paceapi.rate_limit.scope": event.scope,
            "paceapi.rate_limit.result": "allowed" if decision.allowed else "denied",
        }
        if self._rate:
            told["paceapi.rate_limit.rate"] = str(decision.rate)
        self._decisions.add(1, {**told, "paceapi.rate_limit.kind": kind})
        if kind == "count" and not decision.allowed:
            span = get_current_span()
            # A span that has ended, as the request's has for a task that
            # outlives it, would log a warning for every attribute.
            if span.is_recording():
                span.set_attributes(told)

    def on_store_error(self, event: StoreErrorEvent) -> None:
        """Count a time that a store did not count."""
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
