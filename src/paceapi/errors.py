"""The exceptions paceapi raises."""


class PaceError(Exception):
    """Base class for every exception paceapi raises."""


class InvalidRateError(PaceError, ValueError):
    """A rate has an invalid limit or period, or its text cannot be parsed as a rate."""


class MissingKeyError(PaceError):
    """A limit's key returned no value, so the request had no key to count against.

    This usually means a key that depends on the signed-in user ran for an
    anonymous request. Handle that case with `first_of(...)`, or pass
    `on_missing_key="skip"` to the limit if such requests should not be limited.
    """


class StoreUnavailableError(PaceError):
    """A request was not counted because its store keeps failing and is being bypassed.

    Raised only by a limiter with `on_store_error="raise"`, for a request that
    did not call the store at all. Its cause is the store's most recent
    failure. A request that did call the store raises the store's own error.
    """
