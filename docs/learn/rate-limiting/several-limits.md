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

## A whole router, or the whole app

A limit is a dependency, so it goes wherever FastAPI takes `dependencies`: on a
route, on an `APIRouter`, on `include_router()` or on `FastAPI()` itself.

```python
--8<-- "examples/several_limits.py:router"
```

## Each route counts on its own, unless you name the limit

A limit keeps a separate count for each route it is attached to. The route is
identified by its method and its path as you declared it, so `/items/1` and
`/items/2` share a count, while `GET /items` and `POST /items` do not.

This means `"10/minute"` on a router gives every route ten a minute each. Give
the limit a `name` when the routes should draw on one allowance, as the router
above does. A name also lets you pick the routes yourself:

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

The response headers describe the limit the caller is closest to using up.

## Requests that count for more

Some requests are heavier than others. `cost` says how much one counts for:

```python
--8<-- "examples/several_limits.py:cost"
```

Like the key and the rate, the cost can be a dependency: one that returns the
number of items in a batch, for example.
