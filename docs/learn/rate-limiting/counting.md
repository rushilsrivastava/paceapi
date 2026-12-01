# Counting what matters

A limit counts each request once, for one unit, before the endpoint runs. That
is the right thing for most routes. This page is about the three cases where it
is not: a cost you only know afterwards, counting only the requests that
failed, and a WebSocket, where one connection carries many messages.

## A cost you only know afterwards

A reply from a language model costs as many tokens as it turns out to have. You
cannot count them on the way in. A meter lets the request in while the caller
has anything left, and counts what it cost when that is known:

```python
--8<-- "examples/token_budget.py:route"
```

[`limiter.meter(...)`][paceapi.ratelimit.limiter.Limiter.meter] takes the same
rates, `key` and `scope` as `limit()`, and resolves to a
[`Meter`][paceapi.ratelimit.meter.Meter] for the request. Its
[`charge`][paceapi.ratelimit.meter.Meter.charge] counts a cost whether or not it
fits.

Things to know:

- **A caller can go over.** The last request before the budget runs out may
  cost more than is left, and requests in flight at the same moment are all let
  in. What they use is counted all the same, so the caller ends up in debt, and
  the debt is paid off before the next request is let in.
- **A caller with nothing left gets a 429 on the way in**, with `Retry-After`,
  exactly as from `limit()`.
- **The headers show the balance on the way in**, before this request's cost.
- **A request that never finishes is not charged.** If the endpoint fails
  before it calls `charge`, nothing is counted.

A meter can be made by hand as well, for work outside a request:
`Meter(limiter, "user:42", "100000/day", scope="batch")`.

## Only the requests that failed

A login form should not limit people who sign in. It should limit guessing.
`count="failures"` counts a request only if it ends in an error:

```python
--8<-- "examples/login_attempts.py:route"
```

A caller with failures left is let in, and nothing is counted unless the
request fails. A caller with none left gets a 429 before the endpoint runs, so
even the right password has to wait.

What counts as a failure:

- By default, a response with a status of 400 or above. A 429 is the
  exception: being told to slow down, by this limit or by anything else, is not
  the caller getting it wrong.
- `failures={401, 403}` names the statuses that count, and nothing else does.
- **In a FastAPI route, the limit sees failures that are raised**, such as
  `raise HTTPException(401)`. A dependency is told about an exception and never
  sees a response, so an error returned as a `JSONResponse(status_code=401)` is
  not counted.
- **The Starlette [middleware and decorator](starlette.md) see the status of
  every response**, and count a failure whether it is returned or raised. They
  take the same two options.

## WebSockets

A limit on a WebSocket route counts connections: it is checked once, when the
socket connects. To limit what happens on the connection, count each message
with a meter's [`take`][paceapi.ratelimit.meter.Meter.take], which counts a
cost only if it fits:

```python
--8<-- "examples/websocket_messages.py:route"
```

What to do with a message over the limit is yours to decide: say so, as here,
drop it, or close the socket with code 1008. The connection limit and the
message limit keep separate counts, and the message count follows the caller
from one connection to the next. A caller who is out of messages is not let in
on a new connection either, until one fits.

The examples are in
[`examples/`](https://github.com/rushilsrivastava/paceapi/tree/main/examples):
`token_budget.py`, `login_attempts.py` and `websocket_messages.py`.
