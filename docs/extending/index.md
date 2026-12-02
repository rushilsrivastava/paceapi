# Extending paceapi

Seven things in paceapi are meant to be replaced with something of your own.
None of them is a class to inherit from. A key is a function. Each of the
others is a *protocol*: whatever has the right methods will do, and a type
checker tells you when it has not.

| What | It decides | Where to read |
|---|---|---|
| A **store** | where counts and cached values are kept | [A store of your own](store.md) |
| An **algorithm** | what "five a minute" means | [An algorithm of your own](algorithm.md) |
| A **key** | who a request is from | [Keys](../learn/rate-limiting/keys.md#a-function-of-your-own) |
| A **serializer** | how a cached value becomes bytes | [A serializer of your own](serializer.md) |
| An **observer** | what is done with each decision and each failure | [Observability](../learn/observability.md#an-observer-of-your-own) |
| A **header style** | what a response says of a limit | [A header style of your own](headers.md) |
| A **clock** | what time it is | [Testing your app](../learn/rate-limiting/testing.md#control-the-clock) |

A key, an observer and a clock are part of using paceapi at all, so they are
taught where they are first needed, under Learn. The other four have a page
here, each built round an example that runs.

## Two things that hold for all of them

**They are called on the request's own path.** A key, an algorithm's step, a
serializer and an observer all run before the response goes out. What they
cost, every request pays.

**They are held to rules, and the rules have tests.** The project's own stores
and algorithms pass a set of tests written against the protocol and not
against any one of them. The pages for a store and an algorithm say where
those tests are and how to run yours against them. Do: both examples on
those pages had mistakes that only those tests found.
