"""Checking lists of header names, wherever one is given."""

import re
from collections.abc import Sequence
from typing import Final, cast

_A_NAME: Final = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
"""What a header's name is made of."""

CREDENTIALS: Final = ("Authorization", "Cookie")
"""The request headers that say a request is from someone, where a cache names none."""


def texts(what: str, each: str, given: object) -> tuple[str, ...]:
    """Check a list of names: a list, and not one piece of text, with text in it.

    Raises:
        TypeError: If it is not a list of text.
    """
    if isinstance(given, str) or not isinstance(given, Sequence):
        msg = f"{what} must be a list of {each} names; got {given!r}."
        raise TypeError(msg)
    names = cast("Sequence[object]", given)
    if not all(isinstance(name, str) for name in names):
        msg = f"{what} must be a list of {each} names; got {given!r}."
        raise TypeError(msg)
    return tuple(cast("Sequence[str]", names))


def names_of_headers(what: str, given: object) -> tuple[str, ...]:
    """Check a list of header names: each has to be something a header can be called.

    Two names in one piece of text, or a name with a space or a colon in
    it, would match no header, and callers the list was to tell apart
    would be taken for one.

    Raises:
        TypeError: If it is not a list of text.
        ValueError: If one of them could never be a header's name.
    """
    names = texts(what, "header", given)
    if not all(_A_NAME.fullmatch(name) for name in names):
        msg = f"{what} must be a list of header names; got {given!r}."
        raise ValueError(msg)
    return names
