# Deploys and schema changes

During rolling deployments, old and new versions of your application share the same cache simultaneously. `paceapi` prevents cross-version deserialization errors and stale logic without flushing the cache on deploy.

## Release isolation

Pass a build identifier (Git SHA, image tag, or version) as `release=`:

```python
--8<-- "examples/cache_redis.py:store"
```

- **Isolated reads during rollouts:** Each release reads only entries written by that release; old entries expire via TTL.
- **No deploy flush step:** Nothing to delete or scan during deployment, and no risk of old workers repopulating flushed keys with stale formats.
- **Shared invalidations:** `invalidate()`, `set()`, and `delete()` still apply across all releases.

Trade-off: each release starts with a cold cache for non-persistent namespaces.

## Persistent namespaces across deploys

Set `persistent=True` for data independent of application code (reference tables, exchange rates, external responses) so deploys avoid cold starts:

```python
--8<-- "examples/cache_redis.py:namespaces"
```

## Removing a previous release's entries

A release that no longer runs leaves its entries in the store until their TTL, and no other release reads them. To free that memory sooner, call `purge_other_releases()` once the rollout has finished:

```python
--8<-- "examples/cache_redis.py:after-rollout"
```

It removes every entry cached for a release other than the cache's own. Entries of the current release and of `persistent=True` namespaces stay, and nothing is invalidated. Entries cached with no release, before the cache had `release=`, are indistinguishable from persistent ones and also stay until their TTL. On a cache with no `release=`, every release's entries are removed.

Call it after the last process of the previous release has stopped: one that is still running caches again what this removes.

On a store with no `sweep_if` (`MemcachedStore`, a `TieredStore` over one, or a store of your own that omits it), it removes nothing and returns 0. The cache logs one warning the first time, on the `paceapi` logger.

## Automatic model schema fingerprinting

Typed values include a fingerprint of their Pydantic JSON schema. Adding, removing, or changing a model field automatically changes the fingerprint, so old entries safely miss and recompute without manual cache clears. (Untyped JSON values have no schema fingerprint. Neither do responses cached by `@ns.response`, which are stored as bytes: use `release=` or `schema=` for them.)

### Pydantic version upgrades

Because different Pydantic versions can emit slightly different JSON schemas for the same model, mixed-version fleets during a Pydantic upgrade will treat each other's entries as misses (safe, but temporarily lower hit rate).

## Semantic changes (`schema=`)

When the *meaning* of a cached value changes without altering its JSON shape (for example, switching prices from dollars to cents, or changing sort order) or when changing pickled classes under `PickleSerializer`, bump the namespace's `schema=` version:

```python
--8<-- "examples/cache_schema.py:schema"
```

Pass the same `schema=` everywhere you obtain that namespace handle (define the namespace in one module and import it).

During a rolling deploy that does not change `release=`, workers on the old and the new `schema=` write to the same keys. Each reads the other's entry as a miss and overwrites it, so the hit rate stays low until the rollout ends. A new `release=` keeps a separate entry for each release instead: prefer it for a change that ships with a deploy. A `persistent=True` namespace is shared across releases, so `release=` does not separate its entries: bump its `schema=` when the meaning of its values changes.

## When to use `invalidate()` vs. `purge()`

Neither is needed for deploys: use `release=` and `schema=` for code/format changes, `invalidate()` for bad-data incidents, and `purge()` to reclaim memory early (see [Invalidation](invalidation.md)). `purge()` removes every release's entries and those of persistent namespaces: after a deploy, [`purge_other_releases()`](#removing-a-previous-releases-entries) removes only what previous releases left.
