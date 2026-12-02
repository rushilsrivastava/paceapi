# Observability

A limiter tells its observers two things: every decision it makes, and every
failure of its store. That is the one place where logs, metrics and traces
attach, so paceapi itself stays free of them.

## An observer of your own

A failing store needs no observer to be noticed: paceapi logs it on the
`paceapi` logger, at most once a minute while it lasts, and logs the
recovery, as [Failure modes](rate-limiting/failure-modes.md#knowing-that-it-happened)
sets out. An observer is for what that log cannot carry: a count, or a line
about each request of some kind.

An observer is any object with an `on_decision` and an `on_store_error` method.
This one logs the requests that were turned away, and counts the requests
that went by uncounted while the store was failing:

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
whichever kind of limit turned it away. Three things to know about that count:

- A [`Meter.take`][paceapi.ratelimit.meter.Meter.take] that was refused, such as
  a WebSocket message over its limit, is in it too.
- A limit with a cost of zero counts nothing, and turns a caller in debt away
  on a look. Those are not in it.
- A limiter that is switched off, and a request whose key named nobody and was
  skipped, tell no event at all.

A [`StoreErrorEvent`][paceapi.observe.StoreErrorEvent] is told each time the
limiter is asked to count and a store does not, because it has failed. It
carries the error as the store raised it, and the `outcome`: what became of
the request. With the outcome `"fallback"` the fallback store counted, and its
decision follows as an event of its own. Otherwise there is no decision to
tell.

**Its `asked` says whether the store was asked at all.** After a few failures
in a row a store is left alone for a moment, and the limiter's policy answers
without asking it. That tells an event too, with `asked` false and the error
the store last raised, so that nothing an outage touched goes untold. Those
with `asked` true are the calls to the store that failed. See
[Failure modes](rate-limiting/failure-modes.md).

**An event is not a request.** There is one for each store that did not count,
so a limiter whose fallback is failing as well tells two. And a request can
ask the limiter more than once: a meter looks before it lets a caller in and
charges afterwards, and so does a limit that counts only failures. To log an
outage and not every request of it, log the events whose `asked` is true, as
the observer above does.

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

The SDK and the exporter are your app's, set up as
[OpenTelemetry's own guide](https://opentelemetry.io/docs/languages/python/)
describes, before or after the observer is made. Until they are, the observer
counts nothing and costs next to nothing. One observer can be given to every
limiter you have.

| Instrument | Attributes |
|---|---|
| `paceapi.rate_limit.decisions` | `paceapi.rate_limit.scope`, `paceapi.rate_limit.rate` (such as `100/60s`), `paceapi.rate_limit.result` (`allowed` or `denied`), and `paceapi.rate_limit.kind`: `count`, `look` or `charge`, the three kinds above |
| `paceapi.rate_limit.store.duration` (a histogram, in seconds) | `error.type` on a call that failed, and nothing otherwise |
| `paceapi.rate_limit.store.errors` | `paceapi.rate_limit.store.outcome` (`allow`, `deny`, `raise` or `fallback`), `paceapi.rate_limit.store.asked` (false for a request answered while the store was being left alone) and `error.type`, the exception's class, with its module unless it is built in |

Requests turned away are the decisions with a kind of `count` and a result of
`denied`.

The histogram is how long each call to the store took: the call alone, without
any wait in line for it. It comes from `store_seconds` on both kinds of event,
which is `None` for a store in memory, where there is nothing to time. A store
that is getting slow shows here before it shows as timeouts. Its buckets run
from half a millisecond to five seconds; before OpenTelemetry 1.30 an
instrument could not say which buckets suit it, so set them with a view there.

A request that is turned away also marks the span it happened in, if your app
traces its requests, with `paceapi.rate_limit.result`, `paceapi.rate_limit.scope`
and `paceapi.rate_limit.rate`.

Things to know:

- **Who the caller was is never an attribute.** A metric with a series for
  each caller grows without end. If you need to know who is being limited, log
  `event.key` from an observer of your own.
- **The scope is an attribute**, so keep scopes few. A route's own scope is its
  method and its path as declared, such as `GET /items/{item_id}`, never the
  path that was requested. A `scope` you pass yourself should not hold an id.
- **The rate is an attribute too.** A rate that comes from a dependency should
  be one of a few plans. If every customer has a rate of their own, the metric
  has a series for each and the rate says who they are: leave the attribute
  off with `OTelObserver(rate=False)`, which leaves it off the span of a
  request turned away as well. With several rates on one limit, a decision is
  counted under the rate the caller is closest to using up.
- **The errors counter counts what the events do**, as above: each time a
  store did not count, asked or not. Where `asked` is true it is the calls to
  the store that failed. It is not a count of requests.
- **How long the store takes is the call alone**, without the wait in line
  for it. It is the whole call: taking a connection, sending, and reading the
  answer are in it and are not told apart, which is what your Redis client's
  own instrumentation is for.

## Watching a cache

A cache tells its observers what it does as well: every hit, miss, value kept,
invalidation and purge, and every failure of its store or of a serializer.

An observer of a cache is any object with an `on_cache` and an
`on_cache_error` method, given as `Cache(observers=[...])`. The names differ
from a limiter's, so one object can watch both. The same three rules apply.

An event says where it happened, as the namespace, the entity and the
resource, and what the outcome was. The outcomes are listed with
[`CacheOutcome`][paceapi.observe.CacheOutcome], and the events are
[`CacheEvent`][paceapi.observe.CacheEvent] and
[`CacheErrorEvent`][paceapi.observe.CacheErrorEvent]. A hit rate is the hits
over everything that was looked for, counted by namespace: the hits, the
misses, and `stale`, which is a value served past its time while the next is
made. Count by entity only if you have few: a counter for every user is a
series for every user.

The OpenTelemetry observer above watches a limiter. It does not count a
cache's events yet.
