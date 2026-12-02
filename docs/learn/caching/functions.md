# Caching functions

Most of what an app caches is what some function returns: a query, a call to
another service, something worked out. `@ns.cached` keeps it, by the function's
arguments.

```python
--8<-- "examples/cache_functions.py:functions"
```

The whole app is in
[`examples/cache_functions.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/cache_functions.py).

The decorated function takes the same arguments and returns the same type, to
your editor and your type checker as well as when it runs. A call with
arguments it has seen returns what was kept. Callers that ask for the same
missing value at the same moment share one call.

## What the key is made of

Every argument counts, by name and with defaults filled in, so
`load_orders(db, 1)` and `load_orders(db, user_id=1, page=1)` are one call.

That stops being right as soon as an argument is not part of the question. A
database session is a new object on every request, and a key made from it
would never be found again. Worse, a key made from how an object happens to
print can be the same for two different questions. So paceapi never guesses: an
argument that cannot be part of a key is an error when the function is first
called, and `key=` says which arguments do count:

- **Names**, as in `key=("user_id", "page")`.
- **A function** of the arguments it names, for a key that has to be worked
  out. Its parameters are matched to the function's by name.

Nothing that is not named reaches the key. That is the whole rule, and it is
why a cached function can take a session, a client or a request without harm.

## Whose value it is

`scope=` says which entity a call's value belongs to: the name of an argument,
or a function of some. It is what lets `users.scope(42).invalidate()` reach
every value kept for user 42, whichever function made it.

A scope that comes out as `None` means the call is about nobody. Nothing is
read or kept for it, and the function simply runs: a value kept under a
placeholder would be handed to the next caller who is nobody too.

Leave `scope=` out for values that belong to no entity, such as a list of
countries.

## What comes back

The value is kept and comes back as the type the function says it returns, so
`-> list[Order]` gives a list of orders on a hit as well as on a miss. Pass
`type=` when the annotation is not what should be kept. A function that does
not say what it returns keeps plain JSON.

A value has to be exactly the declared type, and to read back equal to itself.
An instance of a subclass, a dictionary where a model is declared and a model
with a `SecretStr` are each refused with a `TypeError` for the caller: kept,
they would come back as something else.

A function decorated with `cached` has to be `async`. One that is not is
refused when it is decorated, with a message that says so: called from a
request it would block every other request while it ran.

## Dropping what is cached

`@ns.invalidates` is the other half. Put it on the function that changes the
data, and whatever was cached under that name is out of date once the function
has returned. If it raises, nothing is invalidated. Both are in the example
above, and [Invalidation](invalidation.md) covers every level.

## Options

`cached` also takes `ttl=`, for this function's values alone, and three options
for values that are costly to make or must never be waited for: `lock=`,
`stale=` and `refresh_after=`. They are on
[Stampedes and stale values](stampedes.md).
