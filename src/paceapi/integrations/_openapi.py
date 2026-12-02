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

    A header style is asked for the headers of one made-up denial, and the
    response is described by the names it gives. A style that sends
    different names for different decisions is described by those.

    Args:
        limiters: The limiters whose header styles to describe.

    Returns:
        An OpenAPI response object. It is made anew for each call.
    """
    headers = {"Retry-After": _header("Whole seconds to wait before trying again.", "1")}
    for limiter in limiters:
        for name, value in _sample(limiter).items():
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


def _sample(limiter: Limiter) -> Mapping[str, object]:
    """The headers a limiter's style sends for a request that was turned away."""
    style = limiter.header_style
    if style is None:
        return {}
    try:
        return style.headers(_DENIED)
    except Exception as error:
        error.add_note(
            f"too_many_requests() asked {type(style).__name__} for the headers of a sample "
            f"request turned away at a rate of {_DENIED.rate}, to learn their names."
        )
        raise


def _header(description: str, sample: object) -> dict[str, object]:
    # Typed loosely: a style may hand back a number where its type says text.
    kind = "integer" if str(sample).isdecimal() else "string"
    return {"description": description, "schema": {"type": kind}}
