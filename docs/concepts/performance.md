# What a limit costs

These are measurements of single calls, made by
[`benchmarks/limits.py`](https://github.com/rushilsrivastava/paceapi/blob/main/benchmarks/limits.py),
which is in the repository so that you can run it on your own machine.

| What was measured | Microseconds a call, median of three runs | Range over every round |
|---|---|---|
| One count in memory, fixed window | 5.4 | 5.3 to 5.7 |
| One count in memory, sliding window | 5.5 | 5.3 to 5.6 |
| One count in memory, token bucket | 4.9 | 4.8 to 5.0 |
| One count in Redis, fixed window | 166 | 151 to 183 |
| One count in Redis, sliding window | 159 | 150 to 175 |
| One count in Redis, token bucket | 160 | 138 to 180 |
| A FastAPI route with no limit | 110 | 107 to 144 |
| The same route with one limit, counted in memory | 146 | 141 to 174 |

## How to read them

- **A count in memory takes about five microseconds**, whichever algorithm
  does the counting.
- **A limit on a FastAPI route adds about 36 microseconds to a request.** That
  is several times a count by itself. Around the count, FastAPI resolves the
  limit and its key as dependencies, the route is named and the headers are
  written, and the count itself takes longer between requests than it does in
  a tight loop.
- **A count in Redis is one round trip.** Here that was about 160 microseconds
  to a server in a container on the same machine. Over a network it is your
  network's latency, and the choice of algorithm does not show.

## What they are not

Each case ran in one event loop, one call after another, with nothing else
going on in the process. So these are the cost of a single call. They say
nothing about throughput, about many callers at once, or about a store under
load.

The two route cases were driven in the same process, with no server and no
network between the client and the app. The 110 microseconds of the route with
no limit is mostly that client and FastAPI itself, and is there to subtract.

## Where they come from

Measured on 1 December 2026, on an Apple Silicon laptop (macOS 26.7, arm64)
that was in ordinary use at the time, with:

- paceapi as it was that day, before its first release
- Python 3.12.9, FastAPI 0.165.0, Starlette 1.10.0
- redis-py 8.2.0 and a Redis 8.12.0 server in a local container

Each run does seven rounds of each case: 20,000 calls a round for a count in
memory, and 2,000 for the others. The table gives the median of the three
runs' medians, and the lowest and highest of all their rounds.

To run it yourself, from a checkout with the development environment
installed:

```bash
just services
just bench --redis redis://127.0.0.1:6391
```

Without `--redis`, the Redis cases are left out.
