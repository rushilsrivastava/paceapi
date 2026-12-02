# Performance

Single-call microbenchmarks measured with [`benchmarks/limits.py`](https://github.com/rushilsrivastava/paceapi/blob/main/benchmarks/limits.py).

| Benchmark | Median (µs/call, 3 runs) | Range across all rounds (µs) |
|---|---|---|
| `MemoryStore` — `FixedWindow` | 5.4 | 5.3 – 5.7 |
| `MemoryStore` — `SlidingWindow` | 5.5 | 5.3 – 5.6 |
| `MemoryStore` — `TokenBucket` | 4.9 | 4.8 – 5.0 |
| `RedisStore` — `FixedWindow` | 166 | 151 – 183 |
| `RedisStore` — `SlidingWindow` | 159 | 150 – 175 |
| `RedisStore` — `TokenBucket` | 160 | 138 – 180 |
| FastAPI route (baseline, no limit) | 110 | 107 – 144 |
| FastAPI route + 1 in-memory limit | 146 | 141 – 174 |

## Takeaways

- **In-memory check:** ~5 µs per call across all three algorithms.
- **FastAPI route overhead:** ~36 µs added on top of the baseline route (FastAPI dependency resolution, key lookup, route scoping, and header formatting).
- **Redis check:** 1 round trip (~160 µs against local Docker Redis). Over a network, cost is dominated by network RTT rather than algorithm choice.

## Scope of these numbers

These measure sequential single-call latency on an otherwise idle event loop (with ASGI calls executed in-process, no HTTP server or TCP stack). They do not measure multi-worker throughput, contention, or Redis under load.

## Environment and reproduction

Recorded 1 December 2026 on Apple Silicon (macOS 26.7, arm64) with Python 3.12.9, FastAPI 0.165.0, Starlette 1.10.0, redis-py 8.2.0, and local containerized Redis 8.12.0. Each run executes 7 rounds (20,000 calls/round for in-memory; 2,000 for Redis and FastAPI routes).

Reproduce locally:

```bash
just services
just bench --redis redis://127.0.0.1:6391
```

Omit `--redis` to run in-memory and FastAPI benchmarks only.
