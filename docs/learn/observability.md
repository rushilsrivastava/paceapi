# Observability

A limiter tells its observers two things: every decision it makes, and every
failure of its store. That is the one place where logs, metrics and traces
attach, so paceapi itself stays free of them.

## An observer of your own

An observer is any object with an `on_decision` and an `on_store_error` method.
This one logs the requests that were turned away:

```python
--8<-- "examples/logging_observer.py:observer"
```

Give it to the limiter when you make it:

```python
--8<-- "examples/logging_observer.py:limiter"
```

Three rules:

- **Be quick.** Observers are called on the request's own path, before it is
  answered. Hand slow work to something else.
- **Do not raise.** If an observer does, the request carries on without it and
  the error is logged on the `paceapi` logger, at most once a minute.
- **No `async`.** The methods are plain functions. A limiter refuses an
  observer whose methods are `async` when it is made.

## What an event says

A [`DecisionEvent`][paceapi.observe.DecisionEvent] carries the `scope` that was
counted, the `cost`, the [`Decision`][paceapi.stores.limiting.Decision], the
`key` that names the caller, and whether the count was `forced`.

Not every event is a request. The cost and `forced` tell three kinds apart:

| `cost` | `forced` | What happened |
|---|---|---|
| above zero | no | A request was counted on its way in. `decision.allowed` says whether it was let in |
| zero | either | A look: nothing was counted. A [meter](rate-limiting/counting.md) and a limit that counts only failures look before they let a caller in |
| above zero | yes | A charge: the cost was counted whether or not it fitted, as `Meter.charge` and a failure counted afterwards do. `decision.allowed` says whether the caller stayed within the limit |

To count the requests a limit turned away, count the events of the first kind
whose decision was not allowed. Each such request tells exactly one of them,
whichever kind of limit turned it away.

A [`StoreErrorEvent`][paceapi.observe.StoreErrorEvent] carries the error as
the store raised it, and the `outcome`: what became of the request. When the
store fails there is no decision to tell, so the request shows only here. The
exception is the outcome `"fallback"`: the fallback store counted the request,
and its decision follows as an event of its own. See
[Failure modes](rate-limiting/failure-modes.md).

## OpenTelemetry

[`OTelObserver`][paceapi.integrations.otel.OTelObserver] counts both kinds of
event as OpenTelemetry metrics:

```python
--8<-- "examples/otel_metrics.py:limiter"
```

It needs OpenTelemetry's API and nothing more. A recent FastAPI installs that
already. Otherwise:

```bash
pip install "paceapi[otel]"
```

The SDK and the exporter are your app's, set up as for anything else you
measure. Until they are, the observer counts nothing and costs next to nothing.

| Counter | Attributes |
|---|---|
| `paceapi.ratelimit.decisions` | `paceapi.scope`, `paceapi.rate` (such as `100/60s`), `paceapi.allowed`, and `paceapi.kind`: `count`, `look` or `charge`, the three kinds above |
| `paceapi.store.errors` | `paceapi.outcome` (`allow`, `deny`, `raise` or `fallback`) and `error.type`, the name of the exception's class |

Requests turned away are the decisions with `paceapi.kind` of `count` and
`paceapi.allowed` false.

A request that is turned away also marks the span it happened in, if your app
traces its requests, with `paceapi.ratelimit.denied`, `paceapi.scope` and
`paceapi.rate`.

Things to know:

- **Who the caller was is never an attribute.** A metric with a series for
  each caller grows without end. If you need to know who is being limited, log
  `event.key` from an observer of your own.
- **The scope is an attribute**, so keep scopes few. A route's own scope is its
  method and its path as declared, such as `GET /items/{item_id}`, never the
  path that was requested. A `scope` you pass yourself should not hold an id.
- **How long the store takes is not measured.** An event carries no timing,
  and timing every call would cost the in-memory path for something your Redis
  client's own instrumentation already measures.
