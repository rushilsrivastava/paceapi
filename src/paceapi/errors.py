"""The errors paceapi raises."""


class PaceError(Exception):
    """Base class for every error paceapi raises."""


class InvalidRateError(PaceError, ValueError):
    """A rate has a limit or period that cannot work, or its text is not a rate."""


class MissingKeyError(PaceError):
    """A limit's key returned nothing, so there was no one to count the request against.

    This usually means a key that depends on the signed-in user ran for an
    anonymous request. Cover that case with `first_of(...)`, or pass
    `on_missing_key="skip"` to the limit if such requests should not be limited.
    """


class StoreUnavailableError(PaceError):
    """A request was not counted because its store keeps failing and is being left alone.

    Raised only by a limiter with `on_store_error="raise"`, for a request that
    did not try the store at all. Its cause is what the store last failed with.
    A request that did try the store gets the store's own error.
    """
