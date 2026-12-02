"""How one part of a name in a store is written, so that parts can be joined safely."""

import hashlib
from functools import lru_cache
from typing import Final
from urllib.parse import quote

LONGEST_PART: Final = 128
"""Parts longer than this many characters are stored as a digest instead."""


def part(text: str) -> str:
    """Make one part of a storage key.

    Percent-encoding leaves no ":" inside a part, so two parts can never run
    together. A part that is long once encoded is replaced by a digest, so a
    caller who controls the key cannot make the store hold arbitrarily large
    strings. The "#" that marks a digest never appears in an encoded part.
    """
    if len(text) > LONGEST_PART:
        return _digest(text)  # encoding only makes it longer
    return _short(text)


@lru_cache(maxsize=4096)
def _short(text: str) -> str:
    """A part that may be short enough to keep as it is.

    Remembered, because a limit works out the same two parts for every
    request of a caller: the scope, which is one of a few, and the key.
    What is remembered is no longer than the longest part.
    """
    encoded = quote(text, safe="", errors="surrogatepass")
    return _digest(text) if len(encoded) > LONGEST_PART else encoded


def _digest(text: str) -> str:
    return "#" + hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
