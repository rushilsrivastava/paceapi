# Contributing

Thanks for contributing to `paceapi`. This guide covers local setup, required checks, and engineering standards.

## Setup

Install [uv](https://docs.astral.sh/uv/), [just](https://just.systems/), and Docker (required for Redis/Valkey integration tests):

```bash
git clone https://github.com/rushilsrivastava/paceapi
cd paceapi
just install
```

Install git hooks with `prek install` or `pre-commit install` to run checks before each commit.

## Commands

| Command | Description |
|---|---|
| `just fmt` | Format code and apply safe lint fixes |
| `just lint` | Run ruff format/lint checks, typos, and zizmor |
| `just types` | Type-check with pyright, mypy, and ty (strict mode, Python 3.12 and 3.15) |
| `just services` | Start local Redis and Valkey containers |
| `just test` | Run pytest (extra args forwarded) |
| `just test-uvloop` | Run pytest on uvloop, as one CI job does |
| `just smoke` | Serve an example with uvicorn and request three routes, as one CI job does |
| `just bench` | Run the microbenchmarks behind [Performance](https://rushilsrivastava.github.io/paceapi/concepts/performance/) |
| `just cov` | Run tests with 100% branch coverage gate (starts Docker services) |
| `just docs` | Build documentation in strict mode |
| `just build` | Build sdist/wheel, run twine + pyright `--verifytypes`, and verify the built package (`py.typed`, sdist contents, wheel import) |
| `just check` | Run all CI gates on your local Python version |

## Standards

- **TDD first:** Write a failing test before implementing the change.
- **100% branch coverage:** Keep branch coverage at 100%.
- **Strict typing:** pyright, mypy, and ty all gate CI in strict mode. Avoid `Any` in public signatures, and include an error code and reason on any ignore comment. Add cases in `tests/typing/` for public signature changes.
- **Google-style docstrings:** All public symbols need Google-style docstrings (rendered in the API reference).
- **Minimal dependencies:** Starlette is the only required runtime dependency. Optional extras must be imported only by the module that uses them.
- **Real Redis/Valkey tests:** Never fake Redis; tests run against real servers started by `just services` using isolated prefixes (never `FLUSHDB`).
- **No global mutable state:** Keep configuration on instances passed into your app.
- **`asyncio`, not `anyio`:** Use standard-library `asyncio` primitives for locks, timeouts, and tasks.
- **Tested documentation:** Python blocks in `docs/` may contain only snippet includes (`--8<--`) from `examples/` or `tests/`. Add new examples under `examples/` with tests in `tests/examples/`.
- **Tested README:** `tests/test_docs.py` executes every Python block in `README.md`, and the quickstart must match `examples/quickstart.py` verbatim.

## Public API changes

See [Stability and versioning](https://rushilsrivastava.github.io/paceapi/concepts/stability/) for what is considered public.

`tests/api_surface.txt` tracks every public symbol and signature. After an intentional public API change, run `just api-surface`, review the diff, update `tests/typing/`, and commit both.

## Commits and releases

Follow [Conventional Commits](https://www.conventionalcommits.org/) for commit messages and PR titles (e.g., `feat: add token bucket algorithm`, `fix: honor retry-after on fallback`). Releases and changelogs are automated from commit history, so write each title as one short, plain statement of what changed.

## Security

Do not open public issues for security vulnerabilities. Follow the [security policy](https://github.com/rushilsrivastava/paceapi/blob/main/SECURITY.md).
