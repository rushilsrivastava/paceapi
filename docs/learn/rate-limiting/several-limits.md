# Several limits

One rate on one route is rarely the whole story. This page covers rates that
apply together, limits on many routes at once, and requests that should count
for more than one.

## Two rates at once

Give `limit()` several rates and a request has to fit all of them:

```python
--8<-- "examples/several_limits.py:rates"
```

A request that does not fit every rate is counted against none of them. The
caller is told about the rate they have to wait longest for.

The whole app is in
[`examples/several_limits.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/several_limits.py).

## A whole router, or the whole app

A limit is a dependency, so it goes wherever FastAPI takes `dependencies`: on a
route, on an `APIRouter`, on `include_router()` or on `FastAPI()` itself.

```python
--8<-- "examples/several_limits.py:router"
```

## Each route counts on its own, unless you give the limit a scope

A limit keeps a separate count for each route it is attached to. The route is
identified by its method and its path as you declared it, with the prefix of
every router it is included in. So `/items/1` and `/items/2` share a count,
while `GET /items` and `POST /items` do not, and neither do `/users/` and
`/orders/` when two routers both declare `/`.

This means `"10/minute"` on a router gives every route ten a minute each. Give
the limit a `scope` when the routes should draw on one allowance, as the router
above does. A scope also lets you pick the routes yourself:

```python
--8<-- "examples/tenant_quota.py:quota"
```

## When several limits meet

A request can pass through more than one limit: one on the app, one on the
router and one on the route. They are checked in that order.

Each `limit()` is all or nothing across its own rates, but separate limits are
separate steps. A request that an earlier limit allows and a later one turns
away has still been counted by the earlier one. Put rates that must stand or
fall together in one `limit()`.

Two limits with the same rate that meet on one route are the same count, and
the request is added to it twice. Give one of them a `scope`, or drop one.

The response headers describe the limit the caller is closest to using up.

## Requests that count for more

Some requests are heavier than others. `cost` says how much one counts for:

```python
--8<-- "examples/several_limits.py:cost"
```

Like the key and the rate, the cost can be a dependency: one that returns the
number of items in a batch, for example.
