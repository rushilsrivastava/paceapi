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
