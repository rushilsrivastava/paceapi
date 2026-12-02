# What it costs

These are measurements of single calls, made by the three scripts in
[`benchmarks/`](https://github.com/rushilsrivastava/paceapi/tree/main/benchmarks),
which are in the repository so that you can run them on your own machine.

## A limit

| What was measured | Microseconds a call, median of three runs | Range over every round |
|---|---|---|
| One count in memory, fixed window | 4.4 | 4.3 to 4.7 |
| One count in memory, sliding window | 4.5 | 4.4 to 4.6 |
| One count in memory, token bucket | 4.0 | 3.9 to 4.0 |
| One count in Redis, fixed window | 153 | 150 to 171 |
| One count in Redis, sliding window | 154 | 152 to 164 |
| One count in Redis, token bucket | 152 | 147 to 158 |
| A FastAPI route with no limit | 106 | 102 to 111 |
| The same route with one limit, counted in memory | 136 | 132 to 140 |

- **A count in memory takes four to five microseconds**, whichever algorithm
  does the counting.
- **A limit on a FastAPI route adds about 30 microseconds to a request.** That
  is several times a count by itself. About ten of them are FastAPI resolving
  two more dependencies, the limit and its key, whatever those do. The rest is
  the limit's own work: the key is read, the route is named, the count is
  made and the headers are written. All of it takes two to three times as
  long between requests as it does in a tight loop, where the same code is
  run again while it is still warm.
- **A count in Redis is one round trip.** Here that was about 150 microseconds
  to a server in a container on the same machine. Over a network it is your
  network's latency, and the choice of algorithm does not show.

## The cache

| What was measured | Microseconds a call, median of three runs | Range over every round |
|---|---|---|
| A value read from memory, where it was kept | 9.7 | 9.4 to 10.6 |
| A value loaded and kept in memory | 69 | 68 to 71 |
| A value read from Redis, where it was kept | 182 | 172 to 189 |
| A value loaded and kept in Redis | 404 | 393 to 419 |
| A FastAPI route with nothing kept | 112 | 111 to 113 |
| The same route, its response kept on the route | 146 | 144 to 149 |
| The same route, its response kept in front of the app | 133 | 130 to 142 |

- **A hit in memory takes about ten microseconds.** A hit in Redis is one
  round trip, as a count is.
- **A miss costs more than a hit**, before whatever the load itself costs,
  which here is nothing: several times as much in memory, and about twice in
  Redis. The load is run so that whoever asks meanwhile waits for it, and
  what it gives is turned into bytes and written. In Redis that is a read
  and then a write: two round trips.
- **A response that is kept is not free.** The route here does no work, so
  the cache has almost nothing to save. Kept on the route, it adds about 35
  microseconds, all of them its own cost. Kept in front of the app, where
  FastAPI is not reached at all, the request takes about 20 longer than the
  bare route: the cache's cost, less the little it saved. A cache pays for
  itself when the endpoint costs more than that, which is any endpoint that
  asks a database.

## Traffic management

| What was measured | Microseconds a call, median of three runs | Range over every round |
|---|---|---|
| A FastAPI route with no middleware | 118 | 117 to 120 |
| The same route with a concurrency limit | 121 | 119 to 126 |
| The same route with a deadline | 126 | 123 to 152 |
| The same route with load shedding | 123 | 122 to 125 |
| The same route with coalescing | 127 | 126 to 129 |
| The same route with all four | 139 | 136 to 141 |

- **Each adds three to ten microseconds** to a request that nothing happens
  to: no request waits for a place, none runs out of time, none is turned
  away and none shares another's response. All four together add about 20.
- The route with no middleware is slower here than in the tables above
  because the event loop is given a turn after each request, as a server
  gives it one. Without that turn the loop never runs a timer, and load
  shedding, which measures how late the loop is running, reads a loop that is
  never free as the overload it would be.

## What they are not

Each case ran in one event loop, one call after another, with nothing else
going on in the process. So these are the cost of a single call. They say
nothing about throughput, about many callers at once, or about a store under
load, which is where the traffic features earn their keep.

The route cases were driven in the same process, with no server and no
network between the client and the app. The hundred or so microseconds of a
route with nothing on it is mostly that client and FastAPI itself, and is
there to subtract.

Each table is from a sitting of its own, and the machine was not equally busy
in each: the route with nothing on it took 106 microseconds in one and 112 in
another. Compare a row with the bare route of its own table.

## Where they come from

Measured on 2 December 2026, on an Apple Silicon laptop (macOS 26.7, arm64)
that was in ordinary use at the time, with:

- paceapi as it was that day, before its first release
- Python 3.12.9, FastAPI 0.165.0, Starlette 1.10.0
- redis-py 8.2.0 and a Redis 8.12.0 server in a local container

Each run does seven rounds of each case: 20,000 calls a round for a count or a
value in memory, and 2,000 for the others. The tables give the median of the
three runs' medians, and the lowest and highest of all their rounds.

To run them yourself, from a checkout with the development environment
installed:

```bash
just services
just bench --redis redis://127.0.0.1:6391
```

Without `--redis`, the Redis cases are left out.
