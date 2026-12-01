"""The errors paceapi raises."""


class PaceError(Exception):
    """Base class for every error paceapi raises."""


class InvalidRateError(PaceError, ValueError):
    """A rate has a limit or period that cannot work, or its text is not a rate."""
