# Without FastAPI

Everything so far attached a limit to a FastAPI route. paceapi itself depends
only on Starlette, and has two ways to limit a Starlette app: middleware for
the whole app, and a decorator for one endpoint. Both live in
`paceapi.integrations.starlette`, and both work in a FastAPI app as well.

## A limit for the whole app

[`PaceMiddleware`][paceapi.integrations.starlette.PaceMiddleware] counts every
HTTP request before the app chooses a route:

```python
--8<-- "examples/starlette_app.py:app"
```

Each caller gets one allowance across the whole app. A request over it is
answered by the middleware with a 429, a JSON body, `Retry-After` and the rate
limit headers, and never reaches your routes.

Give the middleware a `scope` if you add it twice, such as once with a limit
for each second and once for each day. Two limits with the same scope count
against the same allowance.

Starlette makes its middleware when the app starts. A mistake in the
arguments, such as a rate that cannot be read, stops the app from starting.

## A limit on one endpoint

[`limited`][paceapi.integrations.starlette.limited] wraps one endpoint:

```python
--8<-- "examples/starlette_app.py:endpoint"
```

It works on a function that takes the request, `async` or not, and on a method
of an `HTTPEndpoint` class. Each endpoint keeps a bucket of its own unless you
give several the same `scope`.

A request over the limit raises
[`RateLimitExceeded`][paceapi.ratelimit.exceeded.RateLimitExceeded]. Starlette
sends it as a 429 with a plain-text body. To answer in your own way, register
an exception handler for the class, as on
[Headers and errors](headers-and-errors.md#the-429-response).

## Keys

Outside FastAPI there is nothing to inject, so a key is called with the request
and nothing else. The keys that ship with paceapi work as they are, and so
does a function of your own that takes the request:

```python
--8<-- "examples/starlette_app.py:key"
```

[`authenticated_user`][paceapi.keys.authenticated_user] names the user that
Starlette's `AuthenticationMiddleware` found, and returns `None` when nobody is
signed in. Put the authentication middleware before `PaceMiddleware`, or the
limit runs before anyone has been identified.

A key that needs more than the request, such as one that takes the current
user from a FastAPI dependency, is refused when the middleware or the
decorator is made. Use it with `Limiter.limit()` on a FastAPI route instead.

## In a FastAPI app

The middleware is useful in a FastAPI app too. It gives the app one overall
limit that runs before routing and before any dependency. And it puts the
rate limit headers on every response, which a limit on a route cannot do by
itself. [Headers and errors](headers-and-errors.md) has the details.

The whole Starlette app is in
[`examples/starlette_app.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/starlette_app.py).
