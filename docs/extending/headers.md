# Custom header styles

A header style controls which rate limit headers a response carries. `paceapi` ships `X-RateLimit-*` headers (the default) and the [IETF draft `RateLimit` headers](../learn/rate-limiting/headers-and-errors.md#ietf-ratelimit-headers). A custom one is a class with a single method.

## Example: reset as a Unix timestamp

The built-in style reports the reset as seconds remaining. Some APIs report an absolute Unix timestamp instead, and clients written for them expect it:

```python
--8<-- "examples/header_style.py:style"
```

```python
--8<-- "examples/header_style.py:limiter"
```

Full example: [`examples/header_style.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/header_style.py).

## Contract

[`HeaderStyle`][paceapi.ratelimit.headers.HeaderStyle] has one method, `headers()`, which receives a [`Decision`][paceapi.stores.limiting.Decision] and returns the headers describing it.

- **Handles any decision:** Allowed or denied, including one for a rate your app never uses. `too_many_requests()` passes a synthetic decision to discover which headers a style emits for the OpenAPI schema.
- **Called once per limit:** A request that passes several limits calls `headers()` for each, and the response carries the headers of the limit closest to exhaustion. Keep it to formatting a few numbers.
- **`Retry-After` is not part of the style:** The limiter adds it to every 429, even with `header_style=None`.
