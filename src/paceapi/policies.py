"""The choices a limit is given by name: what it does when a key or a store is missing."""

from typing import Literal

type MissingKeyPolicy = Literal["raise", "skip"]
"""What a limit does when its key returns `None`: `"raise"` fails the request
with [`MissingKeyError`][paceapi.errors.MissingKeyError], and `"skip"` means the
limit does not apply to it."""

type StoreErrorPolicy = Literal["allow", "deny", "raise"]
"""What a limiter does when its store fails: let the request through, turn it
away, or raise the store's error."""

type CountPolicy = Literal["all", "failures"]
"""Which requests a limit counts: every one, or only those that end in an error."""
