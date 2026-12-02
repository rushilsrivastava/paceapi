# Limiting by user

IP addresses are shared across NATs and rotate on mobile networks. For authenticated endpoints, key rate limits on the authenticated user instead.

## Dependency-based keys

FastAPI resolves key functions as regular dependencies, so they can depend on your existing authentication:

```python
--8<-- "examples/per_user.py:auth"
```

```python
--8<-- "examples/per_user.py:route"
```

- **Auth runs once per request:** FastAPI caches dependency results per request, so `current_user` is not executed twice. Note that `Security(current_user, scopes=...)` is cached separately from `Depends(current_user)`—use the same wrapper in both the key and the endpoint.
- **Unauthenticated requests are not counted:** `current_user` raises `401` before the rate limit runs, preventing anonymous traffic from consuming quotas or creating keys in the store.
- **Namespace your keys:** Use a prefix like `user:` to avoid collisions with other key types.
- **Quotas are per route by default:** A user-keyed limit on a router gives each user the full rate on every route. Pass `scope=` to share one quota across them (see [Route scopes vs. shared scopes](several-limits.md#route-scopes-vs-shared-scopes)).

Full example: [`examples/per_user.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/per_user.py).

## Dynamic rates per plan

Pass a FastAPI dependency as the sole rate argument to compute rates dynamically per caller:

```python
--8<-- "examples/plan_tiers.py:sources"
```

```python
--8<-- "examples/plan_tiers.py:route"
```

A rate dependency returns a single rate (`str` or `Rate`) or a sequence of rates. Changing a caller's plan switches them to a separate bucket keyed by the new rate.

Full example: [`examples/plan_tiers.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/plan_tiers.py).

## Signed-in and anonymous callers

Use [`first_of`][paceapi.keys.first_of] to try keys in order and use the first non-empty result:

```python
--8<-- "examples/anonymous_or_user.py:keys"
```

```python
--8<-- "examples/anonymous_or_user.py:route"
```

All dependencies in `first_of` are resolved on every request. Pass an optional auth dependency that returns `None` when unauthenticated (not one that raises `401`), so anonymous callers fall through to `client_ip`.

Full example: [`examples/anonymous_or_user.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/anonymous_or_user.py).

## Composite keys

[`combine`][paceapi.keys.combine] scopes limits to a tuple of keys—for example, `combine(user_key, client_ip)` enforces a per-user, per-IP quota.

Because a composite key is narrower than its components, pair it with a standalone limit on the broader dimension when needed (e.g., an IP-only limit alongside `(user, ip)` to prevent one IP from cycling through many accounts).
