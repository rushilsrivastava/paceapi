"""Why a response is not kept, and saying so once for each route."""

import logging
from collections.abc import Mapping
from typing import Final, Literal, NamedTuple, final

from paceapi._logs import say

type Why = Literal["status", "said", "cookie", "vary", "body", "background"]
"""What about a response keeps it from being kept.

Its `"status"`, and what it has `"said"` of itself (`no-store`, `no-cache`,
`private`, `Vary: *`), are an endpoint's say about one response. The rest
is the route's to fix, and is logged.
"""


class Refused(NamedTuple):
    """Why a response is not kept.

    Attributes:
        why: What about it keeps it from being kept.
        header: For `"vary"`, the request header it depends on and its
            route does not list, in lower case.
    """

    why: Why
    header: str = ""


_TO_FIX: Final[Mapping[Why, str]] = {
    "body": (
        "its body is not in memory: it is a StreamingResponse, a FileResponse or another "
        "response sent in pieces. To cache the response, return one whose body is in memory."
    ),
    "background": (
        "it has a background task, which would not run when the cached response is sent. "
        "To cache the response, do the work before returning it."
    ),
    "cookie": (
        "it sets a cookie, which the cached response would send to every caller. To cache "
        "the response, set the cookie on a route that is not cached."
    ),
    "vary": (
        "it has Vary: {header}, and the route does not list that header. To cache the "
        'response, add it to @response: vary=["{header}"].'
    ),
}
"""What is logged of each reason that is the route's to fix."""


@final
class Unkept:
    """Says why a route's response was not kept: once for each reason, by the endpoint's name."""

    def __init__(self, owner: str) -> None:
        self._owner = owner
        self._told: set[Why] = set()

    def tell(self, no: Refused) -> None:
        """Log why a response was not kept, unless it was logged already or is not to be."""
        to_fix = _TO_FIX.get(no.why)
        if to_fix is None or no.why in self._told:
            return
        self._told.add(no.why)
        say(
            logging.WARNING,
            "%s(): a response was not cached, because %s This is logged once for each route.",
            self._owner,
            to_fix.replace("{header}", no.header),
        )
