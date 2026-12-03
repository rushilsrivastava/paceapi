"""Who a request is from, as far as a route that keeps responses can tell."""

import uuid
from collections.abc import Iterable, Sequence
from typing import Final, NamedTuple, cast

from starlette.requests import HTTPConnection


class Caller(NamedTuple):
    """Who a request is from.

    Attributes:
        signed: Whether the request says who it is from: it carries a
            credential header, or the app's authentication has a user
            for it.
        apart: What tells this caller's kept responses from another's:
            what the credential headers carry, the user's identity, and
            the scopes the app's authentication gave the request. `None`
            for a signed request that nothing here tells from another
            caller's.
        by_header: Whether the request carries a credential header. One
            that carries none is known by its user alone, which a cache
            further on cannot see: it tells requests apart by headers.
    """

    signed: bool
    apart: tuple[object, ...] | None
    by_header: bool = False


NOBODY: Final = Caller(signed=False, apart=())
"""A request where who it is from was seen to before the route, as a middleware does."""


def signed_in_user(connection: HTTPConnection) -> object | None:
    """The user the app's authentication has for a request, or `None` if nobody is signed in.

    The user is what Starlette's `AuthenticationMiddleware` sets. Anything
    but `False` for `is_authenticated` counts as signed in: a user class
    that made it a method, and a user of another kind that does not say.
    Read as signed out, such a user would be sent what is kept for anyone.
    """
    user: object = connection.scope.get("user")
    if user is None:
        return None
    return None if getattr(user, "is_authenticated", True) is False else user


def user_apart(connection: HTTPConnection) -> tuple[object, ...] | None:
    """What tells a request's signed-in user from every other user.

    Returns:
        `()` for a request nobody is signed in to. The user's identity
        and scopes for a user that can be told from another. `None` for
        a signed-in user that cannot: one whose class does not say what
        identifies it, or whose scopes are not text.
    """
    user = signed_in_user(connection)
    if user is None:
        return ()
    who, allowed = _identity(user), _scopes(connection)
    return None if who is None or allowed is None else (who, allowed)


def caller(request: HTTPConnection, credentials: Sequence[str], *, named: bool) -> Caller:
    """Work out who a request is from.

    A user's identity is added to what the credential headers carry, and
    does not stand in for it: one user may hold two tokens that are not
    allowed the same. For the same reason the scopes the app's
    authentication gave the request go with the identity: no header may
    say what a request is allowed.

    Where the cache was told of the headers and the request carries one,
    an identity or scopes that cannot be told are left out and the other
    is kept: what is known of a caller is never dropped for what is not.

    Args:
        request: The request.
        credentials: The request headers that say who a request is from.
        named: Whether the cache was told of those headers. Told, what
            they carry tells one caller from another. Not told, they say
            only that a request is from someone.
    """
    carried = tuple(tuple(request.headers.getlist(name)) for name in credentials)
    by_header = any(carried)
    user = signed_in_user(request)
    if user is None and not by_header:
        return Caller(signed=False, apart=(carried, None))
    who = None if user is None else _identity(user)
    allowed = None if user is None else _scopes(request)
    if (who is None or allowed is None) and not (named and by_header):
        return Caller(signed=True, apart=None, by_header=by_header)
    return Caller(signed=True, apart=(carried, who, allowed), by_header=by_header)


def _scopes(request: HTTPConnection) -> tuple[str, ...] | None:
    """The scopes the app's authentication gave a request, sorted, or `None` if they are not text.

    One user may be signed in to read and signed in to administer, and
    what is kept for the one is not the other's. Scopes that are not text
    cannot be told apart: read as text, an object is where it is in
    memory, which the next request's may be too.
    """
    scopes: object = getattr(request.scope.get("auth"), "scopes", None) or ()
    if not isinstance(scopes, (list, tuple, set, frozenset)):
        return None
    given = tuple(cast("Iterable[object]", scopes))
    texts = [scope for scope in given if isinstance(scope, str)]
    return tuple(sorted(texts)) if len(texts) == len(given) else None


def _identity(user: object) -> tuple[str, str] | None:
    """What identifies a user and its type's name, or `None` for one whose class does not say.

    It is text, a whole number or a UUID, as an entity is. Anything else
    has no text that is one user's alone: a method reads as where its
    object is in memory, which the next user's may be too. A user's
    `display_name` is not asked for instead: two users may share one,
    and here it would be all that keeps their responses apart.

    The type is told too: the account numbered 5 and the one whose key is
    `"5"` are two users.
    """
    try:
        name: object = getattr(user, "identity", None)
    except NotImplementedError:  # what Starlette's own base class does
        return None
    if isinstance(name, bool) or not isinstance(name, (str, int, uuid.UUID)):
        return None
    text = str(name)
    return (type(name).__name__, text) if text else None
