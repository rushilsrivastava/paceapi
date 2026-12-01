"""Rate limiting, caching and traffic management for Starlette and FastAPI."""

from importlib.metadata import version

from paceapi.errors import InvalidRateError, PaceError
from paceapi.ratelimit.algorithms import FixedWindow, SlidingWindow, TokenBucket
from paceapi.ratelimit.limiter import Limiter
from paceapi.rates import DAY, HOUR, MINUTE, SECOND, Rate
from paceapi.stores.limiting import Decision
from paceapi.stores.memory import MemoryStore

__all__ = [
    "DAY",
    "HOUR",
    "MINUTE",
    "SECOND",
    "Decision",
    "FixedWindow",
    "InvalidRateError",
    "Limiter",
    "MemoryStore",
    "PaceError",
    "Rate",
    "SlidingWindow",
    "TokenBucket",
    "__version__",
]

__version__: str = version("paceapi")
