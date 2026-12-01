"""Describing the 429 of a rate limit in the words of OpenAPI."""

from collections.abc import Mapping, Sequence
from typing import Final

from paceapi.ratelimit.limiter import Limiter
from paceapi.rates import Rate
from paceapi.stores.limiting import Decision

_DENIED: Final = Decision(
    allowed=False, rate=Rate(1, 60.0), remaining=0, reset_after=60.0, retry_after=60.0
)
"""A decision to ask a header style about, to learn which headers it sends."""

_KNOWN: Final[Mapping[str, str]] = {
    "X-RateLimit-Limit": "How many requests the rate allows in one period.",
    "X-RateLimit-Remaining": "How many requests are left right now.",
    "X-RateLimit-Reset": "Whole seconds until the full allowance is back.",
    "RateLimit-Policy": "The rate that applies: its quota, and its window in seconds.",
    "RateLimit": "How much of the quota is available, and for how many seconds.",
}
_OTHER: Final = "Where the caller stands against the rate limit."


def too_many(limiters: Sequence[Limiter]) -> dict[str, object]:
    """Describe the 429 that limits counted by some limiters answer with.

    A header style is asked for the headers of one denial, and the response
    is described by the names it gives. A style that sends different names
    for different decisions is described by those of a denial.

    Args:
        limiters: The limiters whose header styles to describe.

    Returns:
        An OpenAPI response object. It is made anew for each call.
    """
    headers = {"Retry-After": _header("Whole seconds to wait before trying again.", "1")}
    for limiter in limiters:
        style = limiter.headers
        sent: Mapping[str, str] = {} if style is None else style.headers(_DENIED)
        for name, value in sent.items():
            headers.setdefault(name, _header(_KNOWN.get(name, _OTHER), value))
    return {
        "description": "Too many requests",
        "headers": headers,
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "properties": {"detail": {"type": "string"}},
                    "required": ["detail"],
                },
                "example": {"detail": "Rate limit exceeded. Try again in 30 seconds."},
            }
        },
    }


def _header(description: str, sample: str) -> dict[str, object]:
    kind = "integer" if sample.isdecimal() else "string"
    return {"description": description, "schema": {"type": kind}}
