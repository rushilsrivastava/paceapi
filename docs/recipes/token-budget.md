# LLM token budget

LLM completions consume a variable number of tokens known only after generation. Use `limiter.meter()` with a `TokenBucket` to check remaining budget on entry and charge actual token usage afterwards.

## Keying and setup

Authenticate callers before metering so unauthenticated headers cannot mint fresh budgets:

```python
--8<-- "examples/token_budget.py:key"
```

Use [`TokenBucket`][paceapi.ratelimit.algorithms.TokenBucket] so overages create debt repaid at the refill rate (window algorithms discard debt at window boundaries):

```python
--8<-- "examples/token_budget.py:limiter"
```

## Standard endpoint

```python
--8<-- "examples/token_budget.py:route"
```

## Streaming responses

Charge tokens in a `finally:` block so clients who disconnect mid-stream are still billed for tokens already generated:

```python
--8<-- "examples/token_budget.py:stream"
```

`meter.charge()` is shielded from task cancellation, so a client disconnect that cancels the streaming generator does not stop the charge. It is still one store call: if the store fails or exceeds `store_timeout`, the charge may or may not have been counted (a call that timed out can still reach the store), and [`on_store_error`](../learn/rate-limiting/failure-modes.md) decides the request's outcome.

## Production considerations

- **One budget across routes:** `scope="tokens"` makes `/chat` and `/chat/stream` draw on the same bucket. Without `scope=`, a meter keeps a separate budget per route.
- **Soft ceiling under concurrency:** Because actual cost is charged post-execution, the final request (or concurrent in-flight requests) can push a caller temporarily negative. Pair the token meter with a standard request-rate limit or concurrency limit to bound simultaneous overages.
- **Response headers reflect entry balance:** `X-RateLimit-Remaining` reports tokens available *before* the current request's `charge()`.
- **Charge on partial work:** Requests that error before calling `meter.charge()` consume nothing—charge in `finally:` whenever upstream compute was already spent.

Full source: [`examples/token_budget.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/token_budget.py).
