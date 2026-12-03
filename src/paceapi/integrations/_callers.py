"""Who a request is from, as far as a route that keeps responses can tell."""

from collections.abc import Sequence
from typing import Final, NamedTuple

from starlette.requests import HTTPConnection


class Caller(NamedTuple):
    """Who a request is from.

    Attributes:
        signed: Whether the request says who it is from: it carries a
            credential header, or the app's authentication has a user
            for it.
        apart: What tells this caller's kept responses from another's:
            what the credential headers carry, and the user's identity.
            `None` for a signed request that nothing here tells from
            another caller's.
    """

    signed: bool
    apart: tuple[object, ...] | None


NOBODY: Final = Caller(signed=False, apart=())
"""A request where who it is from was seen to before the route, as a middleware does."""


def signed_in_user(connection: HTTPConnection) -> object | None:
    """The user the app's authentication has for a request, or `None` if nobody is signed in.

    The user is what Starlette's `AuthenticationMiddleware` sets. Anything
    but `False` for `is_authenticated` counts as signed in. A user class
    that made it a method is taken to be: read as signed out, its users
    would be sent what is kept for anyone.
    """
    user: object = connection.scope.get("user")
    return None if getattr(user, "is_authenticated", False) is False else user


def caller(request: HTTPConnection, credentials: Sequence[str], *, named: bool) -> Caller:
    """Work out who a request is from.

    A user's identity is added to what the credential headers carry, and
    does not stand in for it: one user may hold two tokens that are not
    allowed the same.

    Args:
        request: The request.
        credentials: The request headers that say who a request is from.
        named: Whether the cache was told of those headers. Told, what
            they carry tells one caller from another. Not told, they say
            only that a request is from someone.
    """
    carried = tuple(tuple(request.headers.getlist(name)) for name in credentials)
    user = signed_in_user(request)
    if user is None and not any(carried):
        return Caller(signed=False, apart=(carried, None))
    who = None if user is None else _identity(user)
    if who is None and not (named and any(carried)):
        return Caller(signed=True, apart=None)
    return Caller(signed=True, apart=(carried, who))


def _identity(user: object) -> str | None:
    """What identifies a user, or `None` for one whose class does not say.

    Its `display_name` is not asked for instead: two users may share one,
    and here it would be all that keeps their responses apart.
    """
    try:
        name: object = getattr(user, "identity", None)
    except NotImplementedError:  # what Starlette's own base class does
        return None
    text = "" if name is None else str(name)
    return text or None
