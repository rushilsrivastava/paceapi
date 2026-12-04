# Working on paceapi

paceapi provides rate limiting, caching and traffic management for Starlette
and FastAPI. It is async-native, strictly typed, and depends only on Starlette.

## Design

paceapi is opinionated, and its public API is the product.

- If a combination of options is unsafe or has no legitimate use, make it
  impossible. Do not add a flag, a warning or an escape hatch for it.
- Prefer one app-level setting to an option repeated on every route.
- Reject a misconfiguration at startup or decoration time, not on a request.
- Make the smallest change that solves the problem. Open an issue for
  anything else you find.

## Commands

- `just install` installs every dependency group.
- `just check` runs every gate CI enforces: lint, types, tests with coverage,
  a server smoke test, docs and the package build.
- `just fmt` formats and applies safe lint fixes.
- `just test -k name` runs a subset of the tests.
- `just services` starts the Redis, Valkey, MongoDB and Memcached servers that
  the stores' tests need, with Docker. `just check` starts them for you.

## Rules

- Write the failing test first, and watch it fail before implementing.
- Keep branch coverage at 100%.
- pyright, mypy, and ty all gate CI in strict mode. No `Any` in public signatures, and
  no `# type: ignore` without an error code and a reason.
- A change to a public signature needs a case in `tests/typing/`.
- `tests/api_surface.txt` records every public name and signature. After an
  intentional change, run `just api-surface` and commit the diff.
- Public names need Google-style docstrings.
- Do not add a required runtime dependency. Starlette is the only one.
  Anything else is an optional extra, imported only by the one module that
  needs it: `redis` by `paceapi/stores/redis.py`, `pymongo` by
  `paceapi/stores/mongodb.py` and `emcache` by `paceapi/stores/memcached.py`.
- Test the Redis, MongoDB and Memcached stores against the real servers, never
  a fake.
- A store may switch on the database's own expiry for collections it owns, as
  `MongoStore` does with TTL indexes. It does not create tables, migrate data
  or delete rows on a timer. A changed layout gets new collection names:
  counters and cached values are disposable.
- Use asyncio for timeouts, locks and tasks. Do not import anyio in the
  library. Where no such primitive is needed, plain `async` and `await` keep
  the code independent of the event loop.
- No global mutable state, metaclasses or monkeypatching.
- Keep modules small: one concept each, roughly 300 lines of code at most,
  not counting docstrings and comments.
- Only modules under `paceapi/integrations/` may import FastAPI.
- Docs pages show Python only by including it from `examples/` or `tests/`,
  where a test runs it. Never write Python straight into a page under `docs/`.
- The README's examples are run by `tests/test_docs.py`, and its quickstart is
  `examples/quickstart.py` copied exactly. Change them together.
- Use Conventional Commits for commit messages and pull request titles. The
  changelog is generated from them, so write each title as one short, plain
  statement of what changed: `feat: support Unix socket proxies`.
