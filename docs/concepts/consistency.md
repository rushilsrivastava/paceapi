# What is exact, and what is not

A limit of ten a minute sounds exact. Whether it is depends on where the
counts are kept and on what else is going on. This page says, for each part
of paceapi, what you can rely on to the request and what you cannot. Each
claim is made in full on the page it links to.

## Rate limits

**One process, counts in memory: exact for that process.** Nothing can come
between reading a count and writing it back. With four worker processes each
keeps its own counts, so a caller can have up to four times the limit, and a
restart forgets them. The store holds only so many counts at once
(`max_entries`, 100,000 unless you say), and past that the one counted
against longest ago is forgotten. See [Stores](../learn/rate-limiting/stores.md#in-memory).

**Redis or Valkey: exact across every process.** A limit is checked and
counted by one script inside the server, so two requests that arrive at the
same moment can never both take the last place, however many processes and
machines they come through. The time is the server's, so processes whose own
clocks disagree still count by one. On a cluster the keys of one limit are
written to land in one slot, and the same holds. See
[Stores](../learn/rate-limiting/stores.md#redis).

That is exact counting. What a count *means* is the algorithm's:

- The fixed window and the token bucket do what they say, to the request.
- The sliding window is an approximation by design: it weighs the window
  before by how much of it still overlaps, as if the requests in it had come
  evenly. [Algorithms](algorithms.md) has the arithmetic and what it costs.

**An algorithm of your own, in Redis: exact, and slower.** It runs in your
process between a read and a write that goes through only if nothing changed
meanwhile. A write that keeps losing is answered as over the limit, never let
through uncounted. See
[Stores](../learn/rate-limiting/stores.md#an-algorithm-of-your-own).

### When the store is in trouble

Then a limit is no longer exact, and you choose in which direction.

- **A call that is given up on may still have been counted.** The limiter
  stopped waiting, and the server may have done the work all the same.
- **By default a request the store could not count is let through**, uncounted.
  `on_store_error="deny"` turns it away instead, and `"raise"` raises an
  error for your own code to decide by. None of the three counts it, unless
  the call that was given up on did, as above.
- **A store that keeps failing is left alone for a moment**, up to
  `store_cooldown`, and what comes meanwhile is answered by the same policy
  without the store being asked.
- **With a fallback store there are two counts.** A memory fallback counts in
  each process separately while the first store is failing, and what it
  counted is not carried back when the first store returns.
- **A server short of memory may drop a counter early**, and that caller's
  count starts again.

See [Failure modes](../learn/rate-limiting/failure-modes.md), and
[Stores](../learn/rate-limiting/stores.md#when-redis-is-short-of-memory).

### Things that are not the store

- **A limit counts the requests that reach it.** One that a middleware
  further out answered, or turned away, was never counted.
- **A key that names nobody** fails the request, unless you said to skip it.
  A skipped request is not counted.
- **Several limits on one route are separate steps.** A request that an
  earlier one allows and a later one turns away has still been counted by the
  earlier one. Rates given to one `limit()` stand or fall together. See
  [Several limits](../learn/rate-limiting/several-limits.md#when-several-limits-meet).
- **A cost counted afterwards is not exact.** A meter, and a limit that
  counts only failures, look before the work and count after it. Requests in
  flight together are all let in, and a caller can go past the limit by as
  many as were in flight. See
  [Counting what matters](../learn/rate-limiting/counting.md).

## The cache

**A value is never kept after it was invalidated, whoever was making it.**
Every value records the tokens it was written under, and is kept only if they
still stand when it is written. One that was on its way while its namespace
was invalidated is not kept. See
[Invalidation](../learn/caching/invalidation.md#a-value-that-was-on-its-way).

**An invalidation is one write, and as lasting as the store's writes are.**
What can undo one: a Redis failover that lost the last writes, or a server
restored from a snapshot. A token the server drops for want of memory is safe:
what was kept under it is a miss, never a wrong answer. See
[Invalidation](../learn/caching/invalidation.md#what-can-undo-one).

**The memory store is one process.** A value set or invalidated in one worker
is not seen by another.

**A tiered store trades exactness for round trips, by a bound you set.** For
up to `local_ttl` seconds after anyone else changes something, a process can
still answer from its own copy. A change made through the same store is seen
through it at once. See
[First steps](../learn/caching/first-steps.md#memory-in-front-of-redis).

**A browser that was told it may keep a response does not ask again** until
`client_ttl` is up, whatever is invalidated on the server meanwhile. See
[Caching responses](../learn/caching/responses.md#what-the-client-is-told).

**"Made once" is one process, and one among many at best.** A missing value
is made once in a process however many ask for it together, while the store
can be read. When it cannot, or the cache is switched off, each caller makes
its own. With a lock
it is made by one process among several for as long as the others are willing
to wait: a lock is a courtesy and never a promise. A kept *response* is not
made once: each request that finds nothing kept calls its endpoint. See
[Stampedes and stale values](../learn/caching/stampedes.md).

**A store that fails is a miss for a read and an error for a change.** A
change that was lost without a word would leave stale data behind.

## What is only ever one process's own

A count of requests in flight, how late an event loop is running, and which
requests are being answered at this moment are facts about one process, and
are kept there. Nothing in paceapi shares them between workers. That is every
concurrency limit, deadline, load shedder and coalescing middleware, as
[Putting them together](../learn/traffic/together.md#one-process) says: a
limit of ten places in each of four workers is forty across the app.
