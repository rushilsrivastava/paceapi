# Multi-tenant SaaS caching

This recipe shows how to structure caching for a multi-tenant application:

- Isolate tenant data by `entity="tenant_id"` so one tenant can be invalidated in O(1) without affecting others.
- Use `release=` isolation for tenant data while keeping reference data (`plans`) persistent across deploys.
- Serve expensive dashboard aggregates with `refresh_after=` and `stale=` so requests stay fast, and drain background refresh tasks cleanly on shutdown.

## Lifespan and graceful drain

Background refreshes triggered by `stale=` or `refresh_after=` run after the response returns. Await `cache.drain()` in your lifespan shutdown hook so in-flight refreshes finish before the process exits:

```python
--8<-- "examples/multi_tenant_cache.py:lifespan"
```

## Namespaces

Separate deploy-scoped tenant data from deploy-persistent reference data:

```python
--8<-- "examples/multi_tenant_cache.py:namespaces"
```

## Cached queries

Declare explicit `key=` arguments and return types. `@tenants.cached` round-trips Pydantic models and fingerprints their JSON schema automatically:

```python
--8<-- "examples/multi_tenant_cache.py:cached"
```

## Routes and scoped invalidation

Writes invalidate only what changed—a single resource (`settings`) or every cached value for one tenant (`tenants.entity(tenant_id).invalidate()`):

```python
--8<-- "examples/multi_tenant_cache.py:routes"
```

The routes omit authentication to stay on caching. `entity=` separates cache entries and is not access control: check that the caller may act on `tenant_id` before reading or writing.

## Key details

- **Background refreshes cannot use request-scoped resources.** Functions decorated with `stale=` or `refresh_after=` may run after the HTTP request finishes, so they must open any DB sessions or clients they need rather than reusing a closed request dependency.
- **`lock=True` is best-effort cross-process coordination.** In multi-worker deployments with `RedisStore`, one worker refreshes while peers wait up to `lock_wait` (default 5s); if the lock expires (`lock_ttl`, default 30s) or `lock_wait` elapses, another worker may also compute the value.
- **Persistent namespaces survive rolling deploys.** When a Pydantic model's schema changes, its fingerprint changes automatically; bump `schema=` if the meaning of a field changes without changing its shape.

Full source: [`examples/multi_tenant_cache.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/multi_tenant_cache.py).
