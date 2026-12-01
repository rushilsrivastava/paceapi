# paceapi

Rate limiting, caching and traffic management for Starlette and FastAPI.

!!! warning "Pre-alpha"

    Version `0.0.1` only reserves the name on PyPI and has no features. The
    first usable release will be `0.1.0a1`, and the API may change without
    notice until `1.0`.

## What it will do

None of this is implemented yet. This is the plan for the first releases.

- **Rate limiting** keyed on who the caller is, including the authenticated
  user resolved by your own FastAPI dependencies.
- **Caching** for functions and HTTP responses, organised by namespace so
  related entries are invalidated together.
- **Traffic management**: concurrency limits, deadlines and load shedding.
- **Observability** through plain hooks, with optional OpenTelemetry.

## Design goals

- Async-native, with no blocking storage calls on the event loop.
- Strictly typed, and checked with both pyright and mypy.
- One required dependency: Starlette.
- Small, readable modules with protocol-based extension points.
