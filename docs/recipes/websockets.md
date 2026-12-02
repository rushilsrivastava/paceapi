# Limits on a WebSocket

A WebSocket is one connection and many messages, and each wants a limit of its
own. A limit on the route counts connections, once, when the socket connects. A
meter counts each message as it arrives:

```python
--8<-- "examples/websocket_messages.py:route"
```

## What to know

- **A message over the limit is yours to handle.** `take()` says whether the
  message fitted, and counts it only if it did. Say so, as here, drop it, or
  close the socket with code 1008.
- **A caller over the connection limit is refused before the handshake**, with
  a 429. So is a caller who is out of messages, until one fits.
- **The message count follows the caller**, not the connection. Opening a new
  socket does not bring a new allowance.
- **Give the meter a `scope`** when it shares a rate with the connection limit,
  or the two count against one allowance.
- **The key has to work without a request.** A key of your own that takes
  `request: Request` fails on a WebSocket route, with an error that says so,
  because FastAPI has no request to give it. Take the connection as Starlette's
  `HTTPConnection`, which both a request and a WebSocket are, as the keys that
  ship with paceapi do.

The whole app is in
[`examples/websocket_messages.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/websocket_messages.py).
