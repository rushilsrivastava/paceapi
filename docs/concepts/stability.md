# Stability and versioning

`paceapi` is currently in **alpha**. This page defines the public API surface, versioning policy, and compatibility matrix.

## Public API surface

The public API consists of:

- All symbols exported from `paceapi`
- All public symbols in modules listed in the [API reference](../reference.md)

Anything prefixed with `_`, inside an `_`-prefixed module, or absent from the API reference is private and may change without notice.

The full public API signature snapshot is tracked in [`tests/api_surface.txt`](https://github.com/rushilsrivastava/paceapi/blob/main/tests/api_surface.txt) and enforced by CI so unintentional signature changes fail the test suite.

## Versioning policy

`paceapi` follows [Semantic Versioning](https://semver.org).

- **Pre-`1.0` (current):** Minor releases (`0.2` → `0.3`) may include breaking changes, documented under **BREAKING CHANGES** in the [changelog](https://github.com/rushilsrivastava/paceapi/blob/main/CHANGELOG.md) with migration instructions. Patch releases (`0.2.0` → `0.2.1`) do not change the public API.
- **From `1.0` onward:** Breaking changes occur only in major releases after a deprecation period:
    1. Deprecated in a minor release with a `DeprecationWarning` pointing to the replacement (documented in the API reference and changelog).
    2. Retained for at least 6 months and at least one subsequent minor release.
    3. Removed in the next major release.

## Exclusions from stability guarantees

- **Experimental features:** Currently the IETF `RateLimit` header style (tracks an evolving IETF draft).
- **Log and error message text:** Exception types and semantics are stable; wording may change in any release.
- **Internal store layout:** Redis key formats, Lua scripts, and serialized payloads are private implementation details. Breaking storage-format changes that affect live upgrades are still flagged in release notes (for caches, [`release=` isolation](../learn/caching/deploys.md) prevents mixed-version conflicts).
- **Type-checker strictness:** Tighter type annotations may surface new type errors on upgrade without runtime behavioral changes.
- **Benchmark timings.**

## Tested compatibility matrix

CI tests both the minimum declared floor and latest release for every dependency:

| Dependency | Supported & tested |
|---|---|
| Python | 3.12 – 3.15 (while upstream-supported) |
| Starlette | 0.44+ |
| FastAPI | 0.115.7+ |
| `redis` (optional) | 8.0+ |
| `pydantic` (optional) | 2.7+ |
| `opentelemetry-api` (optional) | 1.20+ |
| Servers | Redis 7, Redis 8, Valkey 8, Redis Cluster |

Minimum version bumps happen only in minor releases and are noted in the changelog.
