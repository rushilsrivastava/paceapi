# WebSocket limits

Enforce separate limits on WebSocket connection handshakes (`limiter.limit`) and per-message throughput (`limiter.meter` + `meter.take()`):

```python
--8<-- "examples/websocket_messages.py:route"
```

## Key details

- **Per-message handling:** `await meter.take()` consumes a unit only if it fits and returns a `Decision`. Decide whether to send a warning, drop the frame, or close with code `1008` (Policy Violation).
- **Handshake rejections:** Callers over the connection limit—or already out of message quota—receive HTTP `429` before the WebSocket handshake completes, on servers that implement the ASGI WebSocket Denial Response extension. On other servers the handshake still fails, without that status.
- **Persistent across reconnects:** Message quotas follow the caller key, not the socket instance, so reconnecting does not reset the allowance.
- **Distinct scopes:** Give the message meter its own `scope=` if it uses the same rate as the connection limit.
- **Use `HTTPConnection` in custom keys:** FastAPI does not inject `Request` on WebSocket routes; type custom keys against Starlette's `HTTPConnection` (as all built-in `paceapi` keys do).

Full source: [`examples/websocket_messages.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/websocket_messages.py).
