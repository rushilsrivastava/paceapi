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
  in. What they use is counted all the same, so the caller ends up over the
  limit, in debt.
- **A caller with nothing left gets a 429 on the way in**, with `Retry-After`,
  exactly as from `limit()`.
- **The headers show the balance on the way in**, before this request's cost.
- **A request that never finishes is not charged.** If the endpoint fails
  before it calls `charge`, nothing is counted.

What becomes of a debt depends on the limiter's
[algorithm](../../reference.md#algorithms). A token bucket has
it paid back, at the pace of the rate, before the caller is let in again. A
window forgets it when the window has passed, however deep it was, so a caller
who sends a burst each time they are let in can use several times the budget.
The default is a sliding window. For a budget, give the limiter a token bucket:

```python
--8<-- "examples/token_budget.py:limiter"
```

A budget is only worth something if it belongs to a caller you have checked.
The example's key looks the API key up, and a made-up one gets a 401. Keyed on
whatever a header says, every made-up value would be a new caller with a full
budget:

```python
--8<-- "examples/token_budget.py:key"
```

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

**On its own this is not a cap.** A request is let in before anyone knows
whether it will fail, so guesses sent at the same moment are all let in, however
many there are, and counted afterwards. That is what the ordinary limit in the
example is for: it caps how many attempts an address can make, and the limit on
failures decides how long someone who keeps getting it wrong is kept out. The
two keep separate counts because their rates differ. Two limits with the same
rate on one route count against one allowance, unless each has a `scope` of its
own.

The example counts wrong guesses for an account and an address together. The
key that does it, and what to weigh when choosing one, are in the
[login recipe](../../recipes/login.md).

What counts as a failure:

- By default, a status of 400 or above. A 429 is the exception: being told to
  slow down, by this limit or by anything else, is not the caller getting it
  wrong.
- `failures={401, 403}` names the statuses that count, and nothing else does.
  On a limit for the whole app, name them: the default counts every 404. And
  give that limit a [`scope`](several-limits.md#each-route-counts-on-its-own-unless-you-give-the-limit-a-scope), or each route keeps a count of its
  own failures and a caller has as many tries as there are routes.
- An error that nothing handles is a failure of status 500.
- A request that is cancelled, or whose caller goes away, is not a failure.

### What a limit on a FastAPI route can see

On a FastAPI route the limit is a dependency. FastAPI tells a dependency about
an exception that passes through it, and about nothing else, so:

- **A failure has to be raised.** `raise HTTPException(401)` counts, by its
  status. An error returned as a `JSONResponse(status_code=401)` is not seen.
- **The limit has to come before the dependencies whose failures it counts.**
  If a dependency that checks an API key raises its 401 before the limit has
  run, the limit never hears of it. That is the case when the check is on the
  router or the app, or is listed before the limit on the route.
- **Any other exception counts as a 500**, whatever response a handler of
  yours turns it into. An app that raises errors of its own and answers them
  in handlers is better served by a meter, charged in the endpoint where the
  failure is known: the
  [login recipe](../../recipes/login.md#what-to-know) shows one. A limit that
  counts failures is a meter that is charged by what was raised, and a meter
  is the same thing charged by you.
- **From FastAPI 0.118 a dependency hears of more.** A request that FastAPI
  could not read counts as the 422 it is answered with. An error raised while
  the response is being sent counts as a 500, though the caller was sent
  something else: a streamed body that breaks, a background task that raises.
  Naming the statuses you mean, as the example does, leaves both out. Earlier
  versions tell a dependency about neither.

On a WebSocket route, an exception that ends the connection counts as a 500,
and the caller closing it counts as nothing.

The Starlette [middleware and decorator](starlette.md#counting-only-failures)
see the status of every response, and count a failure whether it is returned or
raised. The middleware counts it before the response is sent. They take the
same two options.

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
message limit keep separate counts, because their rates and scopes differ. With
the same rate and no `scope`, a limit and a meter on one route would count
against one allowance. The message count follows the caller from one connection
to the next. A caller who is out of messages is not let in on a new connection
either, until one fits.

Each of the three has a recipe with what to know before copying it:
[a login throttle](../../recipes/login.md),
[a token budget](../../recipes/token-budget.md) and
[limits on a WebSocket](../../recipes/websockets.md).
