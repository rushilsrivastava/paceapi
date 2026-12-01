"""Rate limiting, caching and traffic management for Starlette and FastAPI."""

from importlib.metadata import version

from paceapi.errors import InvalidRateError, MissingKeyError, PaceError
from paceapi.keys import ClientIP, client_ip, combine, first_of, header
from paceapi.ratelimit.algorithms import FixedWindow, SlidingWindow, TokenBucket
from paceapi.ratelimit.exceeded import RateLimitExceeded
from paceapi.ratelimit.limiter import Limiter
from paceapi.rates import DAY, HOUR, MINUTE, SECOND, Rate
from paceapi.stores.limiting import Decision
from paceapi.stores.memory import MemoryStore

__all__ = [
    "DAY",
    "HOUR",
    "MINUTE",
    "SECOND",
    "ClientIP",
    "Decision",
    "FixedWindow",
    "InvalidRateError",
    "Limiter",
    "MemoryStore",
    "MissingKeyError",
    "PaceError",
    "Rate",
    "RateLimitExceeded",
    "SlidingWindow",
    "TokenBucket",
    "__version__",
    "client_ip",
    "combine",
    "first_of",
    "header",
]

__version__: str = version("paceapi")
