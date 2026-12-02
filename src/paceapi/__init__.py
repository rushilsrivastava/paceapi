"""Rate limiting, caching and traffic management for Starlette and FastAPI."""

from importlib.metadata import version

from paceapi.cache.cache import Cache
from paceapi.cache.namespace import Namespace
from paceapi.cache.serializers import JSONSerializer, PickleSerializer
from paceapi.errors import InvalidRateError, MissingKeyError, PaceError, StoreUnavailableError
from paceapi.keys import (
    ClientIP,
    RequestHeader,
    authenticated_user,
    client_ip,
    combine,
    first_of,
)
from paceapi.ratelimit.algorithms import FixedWindow, SlidingWindow, TokenBucket
from paceapi.ratelimit.exceeded import RateLimitExceeded
from paceapi.ratelimit.headers import IETFRateLimitHeaders, XRateLimitHeaders
from paceapi.ratelimit.limiter import Limiter
from paceapi.ratelimit.meter import Meter
from paceapi.rates import DAY, HOUR, MINUTE, SECOND, Rate
from paceapi.stores.limiting import Decision
from paceapi.stores.memory import MemoryStore
from paceapi.stores.tiered import TieredStore
from paceapi.traffic.concurrency import ConcurrencyLimit, Slot
from paceapi.traffic.deadline import Deadline
from paceapi.traffic.exceeded import ConcurrencyLimitExceeded, DeadlineExceeded, Overloaded
from paceapi.traffic.shed import LoadShedder

__all__ = [
    "DAY",
    "HOUR",
    "MINUTE",
    "SECOND",
    "Cache",
    "ClientIP",
    "ConcurrencyLimit",
    "ConcurrencyLimitExceeded",
    "Deadline",
    "DeadlineExceeded",
    "Decision",
    "FixedWindow",
    "IETFRateLimitHeaders",
    "InvalidRateError",
    "JSONSerializer",
    "Limiter",
    "LoadShedder",
    "MemoryStore",
    "Meter",
    "MissingKeyError",
    "Namespace",
    "Overloaded",
    "PaceError",
    "PickleSerializer",
    "Rate",
    "RateLimitExceeded",
    "RequestHeader",
    "SlidingWindow",
    "Slot",
    "StoreUnavailableError",
    "TieredStore",
    "TokenBucket",
    "XRateLimitHeaders",
    "__version__",
    "authenticated_user",
    "client_ip",
    "combine",
    "first_of",
]

__version__: str = version("paceapi")
