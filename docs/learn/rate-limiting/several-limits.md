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

Three things decide what a request does to an allowance:

- **Which bucket it counts against.** That is the limit's `scope`, its key and
  its rate. Without a `scope`, each route has a bucket of its own.
- **How much it counts for.** That is the `cost`, which is one unless you say
  otherwise.
- **When that amount is known.** A number when the limit is made, a dependency
  that works it out from the request, or a meter for a cost that is only known
  once the work is under way.

### A fixed cost, for routes that share an allowance

```python
--8<-- "examples/several_limits.py:cost"
```

A search and an export draw on one allowance of sixty a minute, and an export
takes ten of it. This is where a fixed cost earns its place: routes that share
a `scope` and are not equally heavy. On a route with a bucket to itself, a
fixed cost only restates the rate. `"60/minute"` at a cost of ten is
`"6/minute"`.

A limit on a router has one cost for every route on it. A second limit with
the same `scope` on one of those routes does not replace that cost. Both
count, so the route takes the two costs added together. To give routes
different costs, put the limit on each route, as above. Or keep one limit on
the router, and let its cost depend on the route:

```python
--8<-- "examples/several_limits.py:by-route"
```

```python
--8<-- "examples/several_limits.py:by-route-router"
```

The cost is a dependency that looks at which route matched, so each request
is counted once, at its own route's cost. A route's name is the name of its
endpoint function, unless you gave it another with `name=`.

### A cost worked out from the request

The cost can be a dependency, like the key and the rate. FastAPI resolves it
before the endpoint runs:

```python
--8<-- "examples/several_limits.py:batch"
```

```python
--8<-- "examples/several_limits.py:dynamic"
```

A batch counts for as many items as it holds. One that does not fit what is
left gets a 429 and counts for nothing, so a smaller one can still use what
remains. A cost that changes from one request to the next makes sense with or
without a `scope`.

Keep the largest cost within the rate. A cost bigger than the whole allowance
can never fit, and is turned away every time: its 429 says so, and carries no
`Retry-After`, since no wait would help. Here the model stops a batch at
fifty items, and a longer one is refused as invalid before it is counted.

### A cost known only once the work is done

Some costs cannot be known before the endpoint runs: the tokens a model's
reply used, or the rows a query returned. For those,
[`limiter.meter()`](counting.md#a-cost-you-only-know-afterwards) lets the
request in while anything is left, and the endpoint counts the cost itself.
`meter.charge(n)` counts it whether or not it fits, and `meter.take(n)` only
if it does.
