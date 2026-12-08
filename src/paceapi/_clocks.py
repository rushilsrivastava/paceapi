"""Checking the clock a limiter or a cache is given."""


def a_clock(clock: object) -> None:
    """Refuse, as a clock, what could not tell the time.

    `None` is no clock, and is taken: the store then uses its own.

    Raises:
        TypeError: If it is a class, or has no `now`.
    """
    if clock is None:
        return
    if isinstance(clock, type):
        msg = f"clock must be an instance, not a class; write {clock.__name__}()."
        raise TypeError(msg)
    if not callable(getattr(clock, "now", None)):
        msg = f"clock must be a clock, as FrozenClock is; {type(clock).__name__} has no now."
        raise TypeError(msg)
