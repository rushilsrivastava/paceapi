"""How a bucket's storage key is put together, and which of several decisions is reported."""

import hashlib
from collections.abc import Sequence
from typing import Final
from urllib.parse import quote

from paceapi.stores.limiting import Decision

LONGEST_PART: Final = 128
"""Key parts longer than this many characters are stored as a digest instead."""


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


def combine(decisions: Sequence[Decision]) -> Decision:
    """Reduce one decision per rate to the one the caller should act on."""
    denied = [decision for decision in decisions if not decision.allowed]
    if denied:
        return max(denied, key=lambda decision: decision.retry_after)
    return min(decisions, key=lambda decision: decision.remaining)
