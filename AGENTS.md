# Working on paceapi

paceapi provides rate limiting, caching and traffic management for Starlette
and FastAPI. It is async-native, strictly typed, and depends only on Starlette.

## Commands

- `just install` installs every dependency group.
- `just check` runs every gate CI enforces: lint, types, tests with coverage,
  docs and the package build.
- `just fmt` formats and applies safe lint fixes.
- `just test -k name` runs a subset of the tests.

## Rules

- Write the failing test first, and watch it fail before implementing.
- Keep branch coverage at 100%.
- Both pyright and mypy run in strict mode. No `Any` in public signatures, and
  no `# type: ignore` without an error code and a reason.
- A change to a public signature needs a case in `tests/typing/`.
- Public names need Google-style docstrings.
- Do not add a runtime dependency. Starlette is the only one.
- No global mutable state, metaclasses or monkeypatching.
- Keep modules small: one concept each, roughly 300 lines at most.
- Only modules under `paceapi/integrations/` may import FastAPI.
- Docs pages show Python only by including it from `examples/` or `tests/`,
  where a test runs it. Never write Python straight into a page under `docs/`.
- The README's examples are run by `tests/test_docs.py`, and its quickstart is
  `examples/quickstart.py` copied exactly. Change them together.
- Use Conventional Commits for commit messages and pull request titles.
