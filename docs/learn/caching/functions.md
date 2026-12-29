# Caching functions

Decorate async functions with `@ns.cached` to memoize results by arguments with automatic single-flight deduplication and typed deserialization.

```python
--8<-- "examples/cache_functions.py:functions"
```

Full example: [`examples/cache_functions.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/cache_functions.py).

`@ns.cached` preserves the function's exact type signature for editors, pyright, mypy, and ty. Concurrent calls for the same uncached key within a process execute the function once.

## Cache keys

Arguments are normalized by parameter name with defaults applied, so `load_orders(db, 1)` and `load_orders(db, user_id=1, page=1)` produce the same key.

Non-serializable arguments (such as database sessions or HTTP clients) cannot be hashed reliably and raise an error on first call rather than silently producing broken keys. Specify which arguments form the key with `key=`:

- **Parameter names:** `key=("user_id", "page")`
- **Key function:** a callable whose parameters match the decorated function's parameter names by name

Any parameter omitted from `key=` is excluded from the cache key.

## Entity scoping

Pass `entity=` (a parameter name or a callable over the function's parameters) to associate entries with an entity so `users.entity(42).invalidate()` invalidates all cached functions for that entity.

If `entity=` evaluates to `None` or to blank text, the decorator bypasses the cache (neither read nor written) so calls without an entity never collide under a placeholder. Omit `entity=` entirely for global values that belong to no entity.

Only decorators bypass the cache for blank IDs. Calling `users.entity(user_id)` directly raises `ValueError` for an empty or whitespace-only string. Validate IDs from requests before calling `entity()`, including when invalidating entries.

## Return types and strictness

`@ns.cached` infers the cache type from the function's return annotation (e.g., `-> list[Order]`). Pass `type=` to override it, or omit annotations for plain JSON.

For example, when wrapping a client method whose annotation does not name the type:

```python
--8<-- "tests/examples/test_cache_options.py:cached-type"
```

Values must match the declared type strictly and round-trip equal to themselves—subclasses, raw dicts where a Pydantic model is declared, or models containing `SecretStr` raise `TypeError` rather than silently corrupting cached values.

Decorated functions must be `async def`; decorating a synchronous function raises an error immediately to avoid blocking the event loop.

## Automatic invalidation

Pair `@ns.cached` with [`@ns.invalidates`](invalidation.md#declarative-invalidation) on write functions. If the write function raises, nothing is invalidated.

## Stampede and background refresh options

`@ns.cached` supports `ttl=`, `lock=`, `stale=`, and `refresh_after=`—see [Stampedes and stale values](stampedes.md).
