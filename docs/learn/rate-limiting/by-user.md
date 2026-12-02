# Limiting by user

An address is a rough guide to who is calling. An office shares one, and a
phone changes its own between two requests. When callers sign in, count them
by account.

## A key that uses your authentication

A key is resolved the way FastAPI resolves any dependency, so it can ask for
the same things your endpoints ask for:

```python
--8<-- "examples/per_user.py:auth"
```

```python
--8<-- "examples/per_user.py:route"
```

- **Authentication runs once.** The key and the endpoint both depend on
  `current_user`, and FastAPI resolves a dependency once per request. There is
  no second database lookup. FastAPI treats `Security(current_user, scopes=...)`
  as a different dependency from `Depends(current_user)`, so if your endpoints
  ask for the user that way, have the key ask the same way.
- **A request that is not signed in counts for nothing.** `current_user`
  answers 401 before the limiter is asked, so a stranger cannot use up anyone's
  allowance or fill the store with keys.
- **Give keys a prefix**, such as `user:`. It keeps a user's key from ever
  matching a key of another kind.
- **The allowance is a user's on one route.** Put on a router, `"100/hour"`
  by user is a hundred an hour on each of its routes. For a hundred an hour
  across them, give the limit a [`scope`](several-limits.md#each-route-counts-on-its-own-unless-you-give-the-limit-a-scope).

The whole app is in [`examples/per_user.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/per_user.py).

## Different rates for different plans

The rate can be a dependency too:

```python
--8<-- "examples/plan_tiers.py:sources"
```

```python
--8<-- "examples/plan_tiers.py:route"
```

A rate dependency returns one rate, or a list of them when several apply. It is
passed to `limit()` on its own, in place of the rates.

A caller who moves to another plan starts a fresh count under the new rate.

The whole app is in [`examples/plan_tiers.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/plan_tiers.py).

## Signed-in callers and everyone else

Some routes serve both. [`first_of`][paceapi.keys.first_of] tries several keys
in order and uses the first that has an answer:

```python
--8<-- "examples/anonymous_or_user.py:keys"
```

```python
--8<-- "examples/anonymous_or_user.py:route"
```

Every key in `first_of` is resolved on every request. Give it an authentication
dependency that returns `None` for a caller who is not signed in, as
`optional_user` does. One that answers 401 would turn anonymous callers away
before the fallback is tried.

The whole app is in
[`examples/anonymous_or_user.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/anonymous_or_user.py).

## Counting combinations

[`combine`][paceapi.keys.combine] keeps a separate count for each combination
of several keys. `combine(user_key, client_ip)` allows each user so much from
each address.

A combined key is narrower than either of its parts, so it never replaces a
limit on one of them. An address that tries a thousand accounts uses a thousand
different combinations, and only a limit on the address alone would notice.
Attach both.
