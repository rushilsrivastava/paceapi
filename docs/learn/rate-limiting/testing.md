# Testing your app

Rate limits get in the way of most tests and are the whole point of a few. This
page covers both.

The tests below are for the app from [Limiting by user](by-user.md), imported
as `per_user`. `ALICE` is the header a signed-in user sends:
`{"authorization": "Bearer user-1"}`.

## Switch the limits off

For a test that is not about rate limits:

```python
--8<-- "tests/examples/test_examples.py:disabled"
```

Inside the block every request is allowed, nothing is counted and no rate
limit headers are sent. The limiter goes back to how it was afterwards, even if
the test fails.

## Control the clock

A test of the limit itself should not sleep. Give the limiter a
[`FrozenClock`][paceapi.testing.FrozenClock], which only moves when you move
it:

```python
--8<-- "tests/examples/test_examples.py:clock"
```

Two things make this easy:

- **Build the app in a function that takes the limiter.** The examples in this
  guide all have a `create_app(limiter)`, so a test can hand in a limiter with
  a clock it controls. Each `Limiter()` also keeps its own counts, so a new one
  for each test means no test sees another's requests.
- **Wait for as long as the response says.** Advancing the clock by
  `Retry-After` works whichever algorithm the limiter uses.

## Sign in as anyone

Keys are dependencies, so FastAPI's `dependency_overrides` works on them and on
whatever they depend on:

```python
--8<-- "tests/examples/test_examples.py:override"
```

The override replaces the authentication, and the limit follows: the requests
are counted for user 7.
