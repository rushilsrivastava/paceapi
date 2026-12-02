# Caching responses

`@ns.response` keeps what a route answers with, and answers the next request
for the same thing without calling the endpoint. It also does the HTTP side:
an `ETag` and 304, `Cache-Control`, `Vary`, and a header that says what
happened.

```python
--8<-- "examples/cache_responses.py:responses"
```

The whole app is in
[`examples/cache_responses.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/cache_responses.py).

## After authentication, always

The decorator goes on the endpoint, under the route's own decorator. FastAPI
calls an endpoint only after every dependency of its route has run, the one
that checks who is calling among them. So a kept response is never sent to a
request that authentication turned away, and there is nothing to configure to
make that so.

On a plain Starlette endpoint, which has no dependencies, whatever must run
before a kept response is sent has to be a decorator written above this one.

## What tells one response from another

A response is told by the request:

- its method, and the route as it was declared;
- its path parameters and its query, whatever order the query is written in;
- each request header named in `vary=`.

The endpoint's other arguments are no part of it. A database session or a
client among them does no harm, and nothing has to be done about them. To tell
responses apart by something else the endpoint is given, a header that is a
dependency for one, name it with `key=`.

## Whose a response is

What is kept with nothing to say whose it is, is for anyone. So a route says
which it is:

- **`scope=`** names the entity a response belongs to: an argument of the
  endpoint, or a function of some, such as the signed-in user. Each has
  responses of their own, and `users.scope(42).invalidate()` reaches them.
- **`private=True`** tells every cache between here and the user not to keep
  the response for anyone else, with `Cache-Control: private`. It keeps
  nothing apart by itself, so it is refused without `scope`, `key`, or a
  `vary` that names `Authorization` or `Cookie`.
- **`shared=True`** says the opposite out loud: everyone who is let in is sent
  the same response, although their requests say who they are from.

A route with none of these, and with no `key=` and no `vary=` that names the
header, keeps one response for anyone. A request to it that carries an
`Authorization` header or a cookie is not anyone: it is answered by the
endpoint and nothing is kept for it, or one caller's response would be sent to
the next. That is logged once for each route, with what to add.

On a public site, that is nearly every browser: a cookie that counts visits
or remembers a choice about cookies is a cookie. A page that is the same for
everyone wants `shared=True`, or almost nothing is answered from the cache
once real browsers arrive. A test client sends no cookie, so a test of the
route does not show it.

**A `key=` is taken to tell callers apart.** Once a route has one, a request
that says who it is from is answered from the cache like any other. So a key
that does not say who is calling, a currency or a page number, shares one
signed-in caller's response with the next. Give such a route a `scope=` as
well, or `shared=True` if sharing is what you mean.

**So is a `scope=`.** A scope that names a caller is what keeps their
responses theirs. A scope that names a thing, a product or a tenant, so that
one product's page can be dropped by itself, is taken the same way: the route
answers signed-in requests from the cache, under the product. If what the
endpoint sends differs by who is asking, a price for members say, the first
caller's page is sent to the next. Then the scope has to say who as well, or
that part of the page has to come from somewhere else.

A scope that comes out as `None` is a request about nobody. It is answered by
the endpoint, and nothing is kept.

## What is kept

An endpoint that returns a `Response` has its status, headers and bytes kept,
and they are sent again as they were. Anything else is kept as the type the
endpoint returns, and FastAPI makes a response of it each time.

A value has to be exactly what the endpoint says it returns, and to read back
equal to itself. A dictionary returned from an endpoint that declares a model
is sent and not kept, and that is logged. Where the annotation is missing, as
with `response_model=` alone, or says less than the truth, pass `type=`.

Nothing is kept of a response that:

- did not succeed, or is a partial one;
- sets a cookie;
- is a `Response` that is streamed, or one built with a background task;
- says `no-store` or `no-cache` itself;
- says it is `private`, unless it is kept for one entity;
- depends, by its own `Vary`, on a request header that `vary=` does not name.

Such a response is sent as the endpoint made it.

Tasks added through FastAPI's `BackgroundTasks` parameter are another matter.
A value returned beside them is kept, and on a hit the endpoint is not called,
so its tasks do not run. Do not hang on a cached route any work that has to
happen for every request.

## What the client is told

- **`ETag`**, on every response that is kept. A client that sends it back in
  `If-None-Match` is answered 304 with no body.
- **`Cache-Control`**, from `client_ttl=` and `private=`. One that the
  endpoint set stands, with `private` added if the route says so.
  `client_ttl` is how long whoever receives the response may keep it, and is
  apart from `ttl`, which is how long the server does. A browser keeps a
  response by its address unless `Vary` says more. So where a response that
  is one user's has a `client_ttl`, name the header that says who is asking
  in `vary=`, as the example above does. Without it, the next person to sign
  in on that browser within that time is shown the last one's. It has a cost
  on the server: a header named in `vary=` is also part of what tells kept
  responses apart, so a caller whose token is renewed starts again with
  nothing kept, and with `Cookie` so does one whose cookies change at all.
  And nothing
  you invalidate reaches what a browser has kept: until `client_ttl` is up it
  shows what it has, without asking. Give one only to what may be that much
  out of date.
- **`Vary`**, with the headers named in `vary=` added to any the response has.
- **`Cache-Status`**, which says what the cache did:

| `Cache-Status` | What happened |
|---|---|
| `paceapi; hit; ttl=41` | Sent from the cache, which has it for 41 seconds more |
| `paceapi; fwd=miss; stored` | Made by the endpoint, and kept |
| `paceapi; fwd=miss` | Made by the endpoint, and not kept |
| `paceapi; fwd=request; stored` | Made because the request asked for a new one, and kept |
| `paceapi; fwd=bypass` | Nothing was read or kept for this request |

## What the client can ask

A request can say how it wants to be answered, with `Cache-Control`:

- **`no-cache`** asks for a response made for it. The endpoint is called, and
  what it makes replaces what was kept.
- **`no-store`** asks for nothing to be read or kept.

Both are always honoured, so anyone who can call the route can make its
endpoint run. A route that must not be called often needs a
[limit](../rate-limiting/first-steps.md) as well as a cache.

## Other methods

`GET` and `HEAD` are kept. Any other method can be named in `methods=`, and one
that has a body needs `key=` as well: the body is no part of what tells
responses apart unless the endpoint says which part of it is.

## Clearing on write

A route that changes the data takes
[`@ns.invalidates`][paceapi.cache.namespace.Namespace.invalidates], as in the
example at the top. [Invalidation](invalidation.md) has every level.

## In front of the whole app

Everything above runs on an endpoint, after its route's dependencies. For
responses that are the same for everyone there is a second form, which answers
before the app is reached at all:

```python
--8<-- "examples/cache_middleware.py:middleware"
```

The whole app is in
[`examples/cache_middleware.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/cache_middleware.py).

[`ResponseCacheMiddleware`][paceapi.integrations.starlette.ResponseCacheMiddleware]
is `@ns.response` put on the whole app. The `ETag`, the headers and what a
request can ask are the same. What differs follows from where it sits:

- **It answers before anything has asked who the request is from.** So it is
  for what is the same for everyone. A request with an `Authorization` header
  or a cookie is passed on to the app, and nothing is read or kept for it. If
  your app tells callers apart by anything else, an API key header for one,
  give `credentials=` the whole list, that header and the two: what you give
  takes the place of the default. And on a site where nobody signs in at
  all, and the only cookies are ones your pages never read, give it an empty
  list: with the default, every browser that carries any cookie is passed on
  to the app and nothing is kept for it.
- **Nothing in the app sees a request that is answered from here**, a limit
  on its route included. A limit that is to count every request goes outside
  this middleware.
- **How a response was built cannot be seen from here.** A streamed response
  that is not an event stream is held to its end and kept, if it is no longer
  than `max_body`. One with a background task is kept as well, and the task
  is not run again when the response is sent from here.
- **A response is told by the scheme, the host and the path that were asked
  for**, the query, and the headers in `vary=`. Only `GET` is kept, and a
  `HEAD` always reaches the app.
- **Every response says in `Vary` which headers tell callers apart**: those
  in `vary=` and those in `credentials=`. A browser two people share, or a
  cache further on, then keeps what it is sent for one of them apart from
  what it is sent for the other.
- **A response that may be kept is held until its last byte**, so that it can
  be kept whole, and is then sent on at once. One that will not be kept is not
  held at all: an event stream, one whose status or headers rule it out, one
  that says it is longer than `max_body`, which is a megabyte by default. One
  that turns out longer is let go as soon as it is.
- **Middleware that adds `Vary` to every response** must be outside this one,
  or have its header named in `vary=`. Starlette's `CORSMiddleware` adds
  `Origin` and its `GZipMiddleware` adds `Accept-Encoding`. Otherwise nothing
  is ever kept.

With `scope=`, a key as a limit takes, each caller has responses of their own.
The key is then taken at its word, and the app is not asked again: whoever
sends what the key reads is sent what is kept under it. So the key must read
something only that caller can send, a token or a session cookie, and never an
address or a name anyone can claim. A token that has been revoked since is
still answered until what is kept for it runs out.

Each caller's responses are filed under that caller, so
`pages.invalidate("public")` does not reach them. Invalidate one caller's with
`pages.scope(whose).invalidate("public")`, where `whose` is what the key gives
for them, and everyone's with `pages.invalidate()`.

Which to use is seldom a hard choice. Use the decorator whenever a response
depends on who is asking: it runs after authentication, and that cannot be got
wrong. Use the middleware for public pages, where not reaching the app at all
is the point.
