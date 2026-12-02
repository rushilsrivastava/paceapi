# What you can rely on

paceapi is in alpha. This page says what that means today, and what it will
mean from `1.0`.

## What is public

- Everything you can import from `paceapi` itself.
- Everything the [API reference](../reference.md) documents: the public names
  of the modules it lists.

A name that starts with an underscore is private. So is everything in a module
whose name starts with one, and anything that is not on that page, however it
can be imported. What is private changes without notice.

The shape of everything public is written out in one file in the repository,
[`tests/api_surface.txt`](https://github.com/rushilsrivastava/paceapi/blob/main/tests/api_surface.txt): every name, and the
parameters of every function and method. A test fails when the code and that
file disagree. So the public API is never changed by accident, and a change
that is meant shows up as a change to that file in the pull request that
makes it.

## Versions

paceapi follows [semantic versioning](https://semver.org).

**Before `1.0`**, which is now, a minor release (`0.2` to `0.3`) may change
or remove something public. Each such change is in the
[changelog](https://github.com/rushilsrivastava/paceapi/blob/main/CHANGELOG.md) under "BREAKING CHANGES", with what to write
instead. A patch release (`0.2.0` to `0.2.1`) changes nothing public. The
names themselves are still being reviewed, and are settled before the first
release that has them.

**From `1.0`**, nothing public is removed, and nothing public changes what it
does in a way that breaks code written against it, except in a major release
and after a warning:

1. It is deprecated in a minor release. It goes on working as before, and
   using it raises a `DeprecationWarning` that names what to use instead. The
   reference and the changelog say the same.
2. It stays for at least six months, and for at least one more minor
   release.
3. It is removed in the next major release after that.

## What is not covered

- **Anything marked experimental.** Today that is the IETF `RateLimit` header
  style, which follows a draft that is still changing.
- **Wording.** What an error message, a log line or a warning says can change
  in any release. The type of an error is covered, and so is what it means.
- **What is kept in a store.** The names of keys, the scripts, and how a
  value is laid out are not for another program to read. A change that would
  make the counts or cached values already in a store unreadable is still
  treated as breaking, for what it does to a system that is running: the
  release notes say what happens on upgrade. For a cache that is usually
  nothing, since [a release reads only what it wrote](../learn/caching/deploys.md).
- **What a type checker accepts.** Types become more exact over time. Code
  that a checker passed can fail it after an upgrade, with nothing behaving
  differently.
- **How long anything takes.**

## What it runs on

Every change is tested on each of these, at both ends of the range:

| | Tested |
|---|---|
| Python | 3.12 to 3.15 |
| Starlette | 0.44 and newer |
| FastAPI | 0.115.7 and newer |
| redis-py, for the Redis store | 8.0 and newer |
| Pydantic, for typed cache values | 2.7 and newer |
| opentelemetry-api, for the OpenTelemetry observer | 1.20 and newer |
| Redis and Valkey servers | Redis 7 and 8, Valkey 8, and Redis Cluster |

The oldest version of each is what a release declares it needs. Raising one
happens in a minor release and is in the changelog. A version of Python is
supported for as long as the Python project supports it.
