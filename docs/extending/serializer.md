# Custom serializers

A cache stores bytes; a serializer converts values to bytes and back. `paceapi` ships [`JSONSerializer`][paceapi.cache.serializers.JSONSerializer] (which restores declared types such as Pydantic models and `Decimal`) and [`PickleSerializer`][paceapi.cache.serializers.PickleSerializer]. A custom one is a class with a `name` and three methods.

## Example: compressed JSON

```python
--8<-- "examples/serializer_compressed.py:serializer"
```

Pass it to a `Cache` (for every namespace) or to a single namespace:

```python
--8<-- "examples/serializer_compressed.py:namespace"
```

Full example: [`examples/serializer_compressed.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/serializer_compressed.py).

A serializer applies to values: `@ns.cached`, `get`, `set` and `get_or_set`. A response cached by `@ns.response` or `ResponseCacheMiddleware` is stored as its body bytes and does not pass through the serializer, so a serializer that compresses or encrypts does not compress or encrypt cached responses.

Compressed output is not text, so it cannot be stored through a Redis client created with `decode_responses=True` (see [Redis / Valkey](../learn/caching/first-steps.md#redis-valkey)).

## What is stored with each value

Every entry records the serializer's **`name`**, the **fingerprint** of the declared type, and the namespace's `schema` number. An entry is only read back by a serializer with the same name, for a type with the same fingerprint, under the same `schema`; anything else is a miss that the next write replaces. Nothing has to be cleared when storage changes:

- **Changing the serializer:** Entries written by the old one become misses and are never passed to the new one's `loads()`.
- **Changing a model:** Its fingerprint changes if the serializer can tell types apart. `JSONSerializer` can, and the example delegates to it. A serializer that returns the same fingerprint for every type relies on `schema=` instead (see [Deploys and schema changes](../learn/caching/deploys.md#semantic-changes-schema)).

Give each serializer a unique `name`, and change it whenever the meaning of its bytes changes.

## Contract

See [`Serializer`][paceapi.cache.serializers.Serializer]:

- **`fingerprint()` runs on every read and write:** Compute it once per type and memoize.
- **`dumps()` raises `TypeError`** for a value it cannot write or that does not match the declared type. The error propagates to the caller, since it is a bug in the program rather than in the cache.
- **`loads()` raises `ValueError`** for bytes that are not a value of the declared type; the cache treats that as an ordinary miss. Any other exception is also a miss, and is reported to cache observers as an error and logged at `WARNING`.
- **`kind` is not always a class:** It is whatever was passed as `type=`, so `list[Order]` is as likely as `Order`, and it is `None` when no type was declared.

!!! warning "Deserialization executes store contents"

    A serializer reads whatever is in the store. If deserializing can execute code, as unpickling can, anyone who can write to the store can run code in your app. Only use such formats with a store that untrusted parties cannot write to.
