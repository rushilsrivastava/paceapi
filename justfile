# List the available recipes.
default:
    @just --list

# Install every dependency group into .venv.
install:
    uv sync

# Format the code and apply safe lint fixes.
fmt:
    uv run ruff format
    uv run ruff check --fix

# Lint without changing any files.
lint:
    uv run ruff format --check
    uv run ruff check
    uv run typos
    uv run zizmor .github

# Write the listing of the public API again, after a change to it that was meant.
api-surface:
    uv run python -m tests.test_api_surface

# Lint the GitHub workflows. Needs actionlint installed separately.
workflows:
    actionlint

# Type-check with all three gating checkers, for the oldest and newest Python as CI does.
types:
    uv run pyright
    uv run mypy
    uv run ty check
    uv run pyright --pythonversion 3.15
    uv run mypy --python-version 3.15
    uv run ty check --python-version 3.15

# Start the Redis, Valkey, MongoDB, and Memcached servers the tests use. Needs Docker.
services:
    docker compose up -d --wait

# Stop those servers and remove them.
services-down:
    docker compose down --volumes

# Run the test suite. Extra arguments go to pytest.
test *args:
    uv run pytest {{ args }}

# Run the test suite on uvloop, as one CI job does.
test-uvloop *args:
    PACEAPI_UVLOOP=1 uv run pytest {{ args }}

# Run the test suite under the 100% coverage gate. The Redis store's tests
# need the servers, and without them the gate fails.
cov: services
    uv run coverage erase
    uv run coverage run -m pytest
    uv run coverage combine
    uv run coverage report

# Measure what a limit, the cache and the traffic middleware cost.
# `just bench --redis redis://127.0.0.1:6391` adds the cases that use Redis.
bench *args:
    uv run python benchmarks/limits.py {{ args }}
    uv run python benchmarks/cache.py {{ args }}
    uv run python benchmarks/traffic.py {{ args }}

# Serve an example with uvicorn and request three routes, as one CI job does.
smoke:
    uv run python -m tests.smoke_server

# Run every gate, as CI does.
check: lint types cov smoke docs build

# Build the documentation in strict mode.
docs:
    uv run zensical build --strict

# Serve the documentation locally with live reload.
docs-serve:
    uv run zensical serve

# Build the sdist and wheel, then check what was built.
build:
    rm -rf dist
    uv build
    uv run twine check --strict dist/*
    # The wheel ships the marker that says it is typed.
    unzip -Z1 dist/*.whl | grep -qx "paceapi/py.typed"
    # The sdist holds only what it should: the same list as CI's.
    ! tar -tzf dist/*.tar.gz | grep -vE '^paceapi-[^/]+/(PKG-INFO|LICENSE|README\.md|pyproject\.toml(\.orig)?|src(/.*)?)?$'
    # The wheel installs by itself, and imports.
    uv run --isolated --no-project --with dist/*.whl python -c "import paceapi; print(paceapi.__version__)"
    uv run pyright --verifytypes paceapi --ignoreexternal
