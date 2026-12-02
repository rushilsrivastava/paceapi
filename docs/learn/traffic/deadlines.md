# Deadlines

A caller who has given up is still being worked for, unless something stops
the work. A deadline gives a request only so long. When its time is up the
work is cancelled and the caller is answered 504. Work that lets itself be
stopped lets go of whatever it held: [what a deadline cannot do](#what-a-deadline-cannot-do)
is below.

## A deadline for one route

```python
--8<-- "examples/deadline.py:imports"
```

```python
--8<-- "examples/deadline.py:deadlines"
```

```python
--8<-- "examples/deadline.py:endpoint"
```

`enforced()` goes on the endpoint itself, under the route decorator. The time
runs from when the endpoint is called to when it returns. An endpoint that has
not returned by then is cancelled, and its caller is answered 504:

```json
{"detail": "The request took longer than its deadline of 5 seconds."}
```

The error is a
[`DeadlineExceeded`][paceapi.traffic.exceeded.DeadlineExceeded], an
`HTTPException`. The whole app is in
[`examples/deadline.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/deadline.py).

## A deadline for the whole app

```python
--8<-- "examples/deadline.py:app"
```

[`DeadlineMiddleware`][paceapi.integrations.starlette.DeadlineMiddleware]
times something else: how long until the response starts. That is everything
the app does for the request, the dependencies of its route included. Once a
response has started, its status has gone out and nothing can take it back, so
the deadline is over, and a streamed body takes as long as it takes.

The two go together. The one on the app is long, and is there so that nothing
waits for ever. The one on a route is as short as that route should be.

Two things follow from where the middleware sits. Its 504 is made outside
the app, so an exception handler of your own is not called for it, as it is
for the decorator's. And its clock starts when the request arrives, so the
time a client takes to send its body is part of what the request has: a slow
upload, or a request that is meant to wait, a long poll say, is answered 504
when the time is up.

## What a deadline cannot do

- **Stop work that will not be stopped.** An endpoint that catches the
  cancellation and carries on is not stopped, and neither is one that holds
  the event loop until its time is up and returns without waiting for
  anything. Under `enforced()` it answers late, as itself: its work is done,
  and a 504 would have its caller ask again. Under the middleware its caller
  is answered 504 once it has let go, and what it sent is dropped. Work that
  it shields goes on after the 504.
- **Stop a thread.** An endpoint that is not `async` runs in one, and
  `enforced()` refuses it when it is decorated. Work an async endpoint hands
  to a thread itself runs on after the 504 in the same way.
- **Cut a response short.** An endpoint that returns a streamed response in
  time has met its deadline, however long the stream then takes.
- **See a dependency's exit through, on Starlette before 1.0.** With
  `DeadlineMiddleware` outside a `BaseHTTPMiddleware`, which every
  `@app.middleware("http")` is, a dependency that yields has its exit
  cancelled at its first `await` when a request is stopped, and what it was
  to let go of may stay held. Put the deadline inside such middleware, or
  keep what must finish out of a dependency's exit.

## What it means for a limiter's store

A rate limit asks its store before the endpoint runs, so `enforced()`, whose
time starts when the endpoint is called, does not cover it. `DeadlineMiddleware`
does, where it is outside the limit. If the store has hung, the request waits
for it, and with such a deadline shorter than the limiter's `store_timeout`
the deadline is what ends the wait. Such a stop counts
against the store, as a timeout would: after a few of them the store is left
alone for a moment, and the limiter's `on_store_error` decides what becomes of
requests meanwhile. It is told to the limiter's observers and logged. See
[Failure modes](../rate-limiting/failure-modes.md).

It counts only where the store had at least half of the request's time. A
request that spent its time on work of its own, or in line for the store
behind a burst, and was stopped a moment into its call, says nothing about
the store: held against it, a burst behind a store that is answering would
look like an outage. Where it was the line that had the time, the log says
that instead. And it counts only where the stop reaches the limiter within a
tenth of a second of the deadline: a store whose client takes longer than
that to let go of a call is held to account by `store_timeout` alone.

A request that goes away for any other reason, a client that hung up for one,
says nothing about the store either.

## In tests

`with quick.disabled():` switches a deadline off for a block, which is also
what you want while stepping through an endpoint in a debugger.
`Deadline(5, enabled=False)` makes one that is off from the start.
