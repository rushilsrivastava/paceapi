# Headers and errors

## The headers on a response

| Header | What it says |
|---|---|
| `X-RateLimit-Limit` | How many requests the rate allows in one period |
| `X-RateLimit-Remaining` | How many are left right now |
| `X-RateLimit-Reset` | Whole seconds from now until the full allowance is back |
| `Retry-After` | Only on a 429: whole seconds to wait before trying again |

`X-RateLimit-Reset` is a number of seconds, not a time of day, so it means the
same thing whether or not the caller's clock agrees with the server's.

When several limits apply to one request, the headers describe the one the
caller is closest to using up.

## Responses the endpoint builds itself

A limit on a route adds the headers to the response FastAPI builds from what
your endpoint returns. When an endpoint returns a `Response` object of its
own, FastAPI sends it exactly as it is, and the headers are not on it. The
same is true of an error response. The limit still applies in both cases.

[`PaceMiddleware`][paceapi.integrations.starlette.PaceMiddleware] puts the
headers on every response the app sends, whatever made it. The one exception
is the 500 for an error nothing handled, which Starlette makes outside every
middleware:

```python
--8<-- "examples/every_response.py:middleware"
```

With no `limit` of its own, adding headers is all the middleware does. It can
also carry a limit for the whole app, which
[Without FastAPI](starlette.md#a-limit-for-the-whole-app) describes. The
headers then describe whichever limit the caller is closest to using up.

## Turning the headers off, or changing them

`Limiter(headers=None)` sends none of the `X-RateLimit-*` headers. A 429 still
carries `Retry-After`.

To send other names or formats, write a class with a `headers(decision)` method
and pass an instance of it as `headers`. See
[`HeaderStyle`][paceapi.ratelimit.headers.HeaderStyle].

## The IETF headers

An IETF draft is working towards standard rate limit headers. paceapi can send
them in place of `X-RateLimit-*`, with `IETF_RATE_LIMIT` from
`paceapi.ratelimit.headers`:

```python
--8<-- "examples/openapi_429.py:ietf"
```

| Header | What it says |
|---|---|
| `RateLimit-Policy: "100/60s";q=100;w=60` | The rate: a quota of 100 in a window of 60 seconds. The name in quotes is the rate itself |
| `RateLimit: "100/60s";a=42;w=18` | 42 are available, and the whole allowance is back in 18 seconds |

The seconds in `RateLimit` depend on what happened to the request:

- On a 429 they are the wait, the same number `Retry-After` carries.
- On any other response they are the seconds until the whole allowance is
  back, the number `X-RateLimit-Reset` carries. With the sliding window that
  can be up to two periods.
- While nothing is counted against the caller they are left out.

Under a sliding window or a token bucket, part of the allowance comes back
sooner than all of it. A client that waits those seconds out is never turned
away, and sends less than the limit allows.

A rate whose period is not a whole number of seconds is described without its
window, because the draft counts in whole seconds. See
[`IETFRateLimitHeaders`][paceapi.ratelimit.headers.IETFRateLimitHeaders].

!!! warning "Experimental"

    These are the headers of `draft-ietf-httpapi-ratelimit-headers-12`, from
    November 2026. The draft has changed its syntax from one version to the
    next and is not a standard yet. This style follows the draft, so what it
    sends may change in any release. `X-RateLimit-*` stays the default,
    because it is what clients read today.

## The 429 response

A request over the limit raises
[`RateLimitExceeded`][paceapi.ratelimit.exceeded.RateLimitExceeded]. It is one
of Starlette's `HTTPException`s, so FastAPI already knows how to send it.

A handler registered for `starlette.exceptions.HTTPException` receives it too.
One registered for `fastapi.HTTPException` does not, because that class is a
narrower one that paceapi, which does not depend on FastAPI, cannot raise.

To give it a response of its own, register a handler for the class. A 429
that `PaceMiddleware` sends for its own limit is made outside your handlers and
does not pass through them.

```python
--8<-- "examples/per_user.py:handler"
```

`error.decision` holds the details of the decision, and `error.headers` holds
the headers the default response would have carried. Pass them on:
well-behaved clients wait for as long as `Retry-After` says.

## In your API's documentation

FastAPI builds its OpenAPI document from what each route declares, and a
dependency cannot declare a response. So a limited route does not say that it
may answer 429 until you tell it, with FastAPI's own `responses` argument and
[`too_many_requests`][paceapi.integrations.fastapi.too_many_requests]:

```python
--8<-- "examples/openapi_429.py:documented"
```

`too_many_requests(limiter)` describes the response a limit sends: the JSON
body, `Retry-After`, and the headers of the limiter's header style. It goes
wherever FastAPI takes `responses`:

- On a router, as here, for every route of the router.
- On one route, beside its `dependencies`.
- On the app, as `FastAPI(responses=too_many_requests(limiter))`, for every
  route. That is how to document a limit in `PaceMiddleware`, which no route
  knows of. An app mounted inside this one documents itself.

A `responses` nearer the route replaces the 429 of one further out, and is not
merged with it. Where limits from two limiters apply to a route, pass both:
`too_many_requests(app_limiter, route_limiter)`.

To document other responses on the same route, merge them where you pass them:
`responses={**too_many_requests(limiter), 404: {"description": "No such report"}}`.
A merge kept in a variable of its own needs a type before mypy accepts it.

It describes the response paceapi sends. If a handler of yours answers
`RateLimitExceeded` in its own way, describe that response yourself, under the
number `429`, and it replaces this one. Under the text `"429"`, FastAPI blends
the two.
