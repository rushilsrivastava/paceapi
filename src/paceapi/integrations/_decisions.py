"""What every integration does with a request: who is nobody, and which decision to show."""

from starlette.requests import HTTPConnection

from paceapi.rates import Rate
from paceapi.stores.limiting import Decision


def nobody(scope: str, *, by_address: bool) -> str:
    """Say why a request could not be counted, and what to do about it."""
    if by_address:
        return (
            f"The limit on {scope} counts callers by address, and the server gave no address "
            "for this connection, as happens over a Unix socket. If your proxy is on the "
            "other end of that socket, use key=ClientIP(trust_unix_socket=True). Or pass "
            "on_missing_key='skip' if such requests should not be limited."
        )
    return (
        f"The key for the limit on {scope} returned nothing, so there is no one to count "
        "this request against. Return a string, cover the gap with first_of(...), or pass "
        "on_missing_key='skip' if such requests should not be limited."
    )


def is_tightest_so_far(connection: HTTPConnection, decision: Decision) -> bool:
    """Whether this decision leaves less than any other limit on the request has.

    Several limits can apply to one request. The headers describe the one
    the caller is closest to exhausting.
    """
    earlier = getattr(connection.state, "paceapi_decision", None)
    if isinstance(earlier, Decision) and earlier.remaining <= decision.remaining:
        return False
    connection.state.paceapi_decision = decision
    return True


def tightest_decision(connection: HTTPConnection) -> Decision | None:
    """The decision that leaves the least, of all the limits that counted this request."""
    found: object = getattr(connection.state, "paceapi_decision", None)
    return found if isinstance(found, Decision) else None


def not_limited(rate: Rate) -> Decision:
    """The decision for a request that no limit applied to."""
    return Decision(allowed=True, rate=rate, remaining=rate.limit, reset_after=0.0, retry_after=0.0)
