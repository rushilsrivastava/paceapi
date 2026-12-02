# Deploys and schema changes

A cache outlives the code that filled it. A new release reads values the old
one wrote, and while a deploy is rolling out the two run side by side, each
reading what the other keeps. This page is about making that safe without
clearing anything.

## A release keeps its own values

Give the cache a name for the release it is part of:

```python
--8<-- "examples/cache_redis.py:store"
```

The name is whatever identifies the build: the commit it was made from, an
image tag, a version. With one, a value is kept for the release that made it.

- **Neither release reads what the other cached**, for as long as both run.
  The old one's values run out their time and are gone.
- **Nothing is cleared when a release goes out.** There is no step in the
  deploy to forget, and none to go wrong.
- **An invalidation still reaches both.** So do a `set` and a `delete`. The
  data changed for everyone, whichever release noticed.

The price is a cache that starts empty with every release. For most values that
is the right price: they are cheap to make again and were made by code that is
being replaced.

### Why not delete the keys on deploy

It is what most apps do first, and it has three problems. The old release is
still running while the keys are deleted, and fills them again with values the
new release cannot trust. Finding the keys means scanning the store. And the
moment after, every value is missing for everyone at once.

A release name has none of them, because nothing is deleted and nothing is
shared.

## Values that every release reads the same

```python
--8<-- "examples/cache_redis.py:namespaces"
```

A namespace made with `persistent=True` is kept from one release to the next.
Use it for values that do not depend on your code: a country's name, an
exchange rate, a file from another service. They are worth more than a cold
start, and the next section is what keeps them safe.

## When a model changes

A value declared with a type is kept with a fingerprint of that type, taken
from its JSON schema. A model that gains, loses or changes a field has another
fingerprint, and what the old model kept is a miss. It is replaced as it is
asked for.

So a changed model needs nothing from you, in a persistent namespace or any
other. A plain JSON value with no declared type has no fingerprint to change.

## When the meaning changes and the shape does not

```python
--8<-- "examples/cache_schema.py:schema"
```

A fingerprint sees shapes. It cannot see that a number used to be dollars and
is now cents, or that a list used to be sorted. For those, raise the
namespace's `schema` number. Values kept under another number are misses.

Every handle for the namespace has to be given the same number, so set it in
the one place the namespace is made. Raise it too when a class changes and
the namespace keeps pickles: pickle cannot tell.

## Upgrading Pydantic

The fingerprint comes from the schema Pydantic generates, and two versions of
Pydantic can generate different schemas for the same model. While a fleet runs
both, each reads only what its own version kept.

Nothing wrong is served: the values are misses across the two. The cost is a
lower hit rate until the upgrade is done, and it is worth knowing before
upgrading Pydantic on the busiest day of the year.

## What invalidate and purge are for

Neither belongs in a deploy. `invalidate()` is for an incident, when something
wrong was cached and must not be served again. `purge()` is housekeeping, for
when the room in the store is wanted back. [Invalidation](invalidation.md)
covers both.
