# Testing

Rate limits should stay out of the way in unrelated tests and run deterministically without `sleep()` in rate-limit tests.

The examples below test the app from [Limiting by user](by-user.md) (imported as `per_user`, with `ALICE = {"authorization": "Bearer user-1"}`).

## Disabling limits

Use `limiter.disabled()` in tests that aren't exercising rate limiting:

```python
--8<-- "tests/examples/test_examples.py:disabled"
```

All requests pass without incrementing counters or emitting rate limit headers. The previous enabled state is always restored on exit. (The same context manager exists on `Cache`, `ConcurrencyLimit`, `Deadline`, and `LoadShedder`.)

To switch limiting off for a whole environment, pass `enabled=` when creating the limiter:

```python
--8<-- "tests/examples/test_rate_limit_options.py:enabled"
```

`limiter.enabled` can also be set while the app is running:

```python
--8<-- "tests/examples/test_rate_limit_options.py:enabled-setter"
```

## A fresh store for each test

A limiter that is shared by every test keeps its counts from one test to the next. Assign [`limiter.store`][paceapi.ratelimit.limiter.Limiter.store] to start a test with nothing counted, without creating the app again:

```python
--8<-- "tests/examples/test_examples.py:fresh-store"
```

`cache.store` does the same for a `Cache`. Make the fixture `autouse=True` to apply it to every test.

## Controlling time with `FrozenClock`

Avoid real sleeps by injecting a [`FrozenClock`][paceapi.testing.FrozenClock]:

```python
--8<-- "tests/examples/test_examples.py:clock"
```

Two patterns keep tests fast and isolated:

- **Use an app factory (`create_app(limiter)`):** Pass a fresh `Limiter(clock=FrozenClock())` per test so tests never share state.
- **Advance by `Retry-After`:** Advancing the clock by `int(response.headers["retry-after"])` works identically across all three algorithms.

A limiter that is created when its module is imported cannot be passed a clock by the test. Assign [`limiter.clock`][paceapi.ratelimit.limiter.Limiter.clock] instead, with a new store, because counts in the old one were made by another clock:

```python
--8<-- "tests/examples/test_examples.py:clock-later"
```

Assigning `None` returns the limiter to the store's own clock. `cache.clock` does the same for a `Cache`.

## Overriding auth dependencies

Because keys are normal FastAPI dependencies, `app.dependency_overrides` works seamlessly for auth and key dependencies:

```python
--8<-- "tests/examples/test_examples.py:override"
```

See also [Testing caches](../caching/first-steps.md#testing).
