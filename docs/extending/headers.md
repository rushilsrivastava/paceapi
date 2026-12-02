# A header style of your own

A limiter's header style decides what a response says of a limit. Two are
built in: the widely used `X-RateLimit-*` headers, which are the default, and
the [IETF draft's](../learn/rate-limiting/headers-and-errors.md#the-ietf-headers)
`RateLimit` headers. One of your own is a class with one method.

## The reset as a time on the clock

The built-in style says how many seconds are left until the allowance is
back. Some APIs give a time instead, in seconds since 1970, and clients
written for them expect that:

```python
--8<-- "examples/header_style.py:style"
```

```python
--8<-- "examples/header_style.py:limiter"
```

The whole file is
[`examples/header_style.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/header_style.py).

## The rules

[`HeaderStyle`][paceapi.ratelimit.headers.HeaderStyle] has one method,
`headers`, which is given a
[`Decision`][paceapi.stores.limiting.Decision] and returns the headers that
describe it.

- **It answers for any decision.** One that was allowed and one that was not,
  and one about a rate your app never uses: `too_many_requests()` asks about
  a made-up decision to learn which headers a style sends, so that it can
  list them in your API's documentation.
- **It is asked once for each limit a request passed**, and the headers that
  are sent are those of the limit the caller is closest to using up.
- **`Retry-After` is not its to send.** A limiter adds it to every 429
  whatever the style, and it stays when headers are turned off with
  `headers=None`.
- **It is called for every response**, and more than once where a route has
  several limits, so it should do no more than format a few numbers.
