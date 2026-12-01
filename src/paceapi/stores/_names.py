"""How one part of a name in a store is written, so that parts can be joined safely."""

import hashlib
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
    encoded = quote(text, safe="", errors="surrogatepass")
    if len(encoded) > LONGEST_PART:
        return "#" + hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
    return encoded
