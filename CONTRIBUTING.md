# Contributing

Thanks for helping. This page covers the setup, the checks every change has to
pass, and how changes are reviewed and released.

## Setup

You need [uv](https://docs.astral.sh/uv/) and [just](https://just.systems/).

```bash
git clone https://github.com/rushilsrivastava/paceapi
cd paceapi
just install
```

To run the checks on every commit, install the git hooks with `prek install`
or `pre-commit install`.

## Checks

| Command | What it does |
|---|---|
| `just fmt` | Formats the code and applies safe lint fixes |
| `just lint` | Lints without changing files |
| `just types` | Type-checks with pyright and mypy, both in strict mode |
| `just test` | Runs the tests; extra arguments go to pytest |
| `just cov` | Runs the tests under the 100% branch coverage gate |
| `just docs` | Builds the documentation in strict mode |
| `just build` | Builds the sdist and wheel and checks them |
| `just check` | Runs everything CI gates on |

## Standards

- **Tests come first.** Write the failing test, watch it fail, then make it pass.
- **Coverage stays at 100%**, counting branches.
- **Types are part of the API.** A change to a public signature needs a case in
  `tests/typing/`.
- **Public names have docstrings** in Google style; they become the API reference.
- **No new runtime dependencies** without an issue agreeing to it first.
  Starlette is the only required one.
- **No global state.** Configuration lives on instances you create and pass in.

## Commits and releases

Commit messages and pull request titles follow
[Conventional Commits](https://www.conventionalcommits.org/), for example
`feat: add token bucket algorithm` or `fix: honour retry-after on fallback`.
Releases and the changelog are generated from them, so there is no changelog
file to edit by hand.

## Security

Please do not open a public issue for a vulnerability. See the
[security policy](https://github.com/rushilsrivastava/paceapi/blob/main/SECURITY.md).
