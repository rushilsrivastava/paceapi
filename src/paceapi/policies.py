"""The policies a limit takes by name: how it handles a missing key or a failing store."""

from typing import Literal

type MissingKeyPolicy = Literal["raise", "skip"]
"""How a limit handles a key that returns `None` or blank text.

`"raise"` fails the request with
[`MissingKeyError`][paceapi.errors.MissingKeyError]. `"skip"` exempts the
request from the limit.
"""

type StoreErrorPolicy = Literal["allow", "deny", "raise"]
"""How a limiter handles a store failure.

`"allow"` allows the request, `"deny"` rejects it, and `"raise"` raises the
store's error.
"""

type CountPolicy = Literal["all", "failures"]
"""Which requests a limit counts: all of them, or only those that end in an error."""
