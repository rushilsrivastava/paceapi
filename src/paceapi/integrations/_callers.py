"""Who a request is from, as far as a route that keeps responses can tell."""

import uuid
from collections.abc import Iterable, Sequence
from typing import Final, NamedTuple, cast

from starlette.requests import HTTPConnection

from paceapi.integrations._routes import matched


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
        user: The user the app's authentication has for a request whose
            caller the cache's own key names, with what identifies that
            user. It tells no kept response from another, as the name
            does that. It is here to be seen unchanged when a response
            is kept.
    """

    signed: bool
    apart: tuple[object, ...] | None
    by_header: bool = False
    user: object = None


NOBODY: Final = Caller(signed=False, apart=())
"""A request where who it is from was seen to before the route, as a middleware does."""


def signed_in_user(connection: HTTPConnection) -> object | None:
    """The user the app's authentication has for a request, or `None` if nobody is signed in.

    The user is what Starlette's `AuthenticationMiddleware` sets. Anything
    but `False` for `is_authenticated` counts as signed in: a user class
    that made it a method, one that does not say, as Starlette's own base
    class does not, and a user of another kind. Read as signed out, such
    a user would be sent what is kept for anyone.
    """
    user: object = connection.scope.get("user")
    if user is None:
        return None
    try:
        signed_in: object = getattr(user, "is_authenticated", True)
    except NotImplementedError:  # what Starlette's own base class does
        return user
    return None if signed_in is False else user


def user_apart(connection: HTTPConnection) -> tuple[object, tuple[str, ...]] | None:
    """What the app's authentication has for a request, within one process.

    The user's class is told with its identity: staff numbered 5 and the
    client numbered 5 are two users. A class is the same only within a
    process, so this is not for a key that is kept in a store.

    Returns:
        Who is signed in, `None` for nobody, and the scopes the request
        was given. `None` instead where one of the two cannot be told
        from another request's: a signed-in user whose class does not
        say what identifies it, or scopes that are not text.
    """
    allowed = _scopes(connection)
    if allowed is None:
        return None
    user = signed_in_user(connection)
    if user is None:
        return (None, allowed)
    who = _identity(user)
    return None if who is None else ((type(user), *who), allowed)


def scheme_headers(connection: HTTPConnection) -> tuple[str, ...]:
    """The request headers the matched route's FastAPI security schemes read, in lower case.

    Such a header says who a request is from, as `Authorization` does,
    whether or not a cache was told of it. There are none for a request
    that has matched no route yet, as in a middleware on its way in, and
    none for a route that is not FastAPI's.
    """
    route = matched(connection.scope)
    dependant: object = getattr(route, "dependant", None)
    if dependant is None:
        return ()
    from paceapi.integrations._security import headers_read  # noqa: PLC0415 - needs FastAPI

    return headers_read(dependant, getattr(route, "dependency_overrides_provider", None))


def caller(
    request: HTTPConnection,
    credentials: Sequence[str],
    *,
    named: bool,
    unnamed: Sequence[str] = (),
    by_key: str | None = None,
) -> Caller:
    """Work out who a request is from.

    A user's identity is added to what the credential headers carry, and
    does not stand in for it: one user may hold two tokens that are not
    allowed the same. For the same reason the scopes the app's
    authentication gave the request go with the identity: no header may
    say what a request is allowed.

    Where the cache was told of the headers and the request carries one,
    an identity or scopes that cannot be told are left out and the other
    is kept: what is known of a caller is never dropped for what is not.

    A caller the cache's own key names is told apart by that name, in
    place of what the headers carry and of the user's identity: the app
    has said who this is, and a token is one sign-in of theirs. The scopes
    still go with the name. Scopes that cannot be told leave nothing to
    tell the request from one of the same caller's that is allowed more.
    The user is noted beside the name, so that a request signed in or out
    while its endpoint ran is seen to be.

    Args:
        request: The request.
        credentials: The request headers that say who a request is from.
        named: Whether the cache was told of those headers. Told, what
            they carry tells one caller from another. Not told, they say
            only that a request is from someone.
        unnamed: The request headers that a security scheme of the route
            reads and that are not among `credentials`. A request that
            carries one is from someone. What it carries tells nobody
            apart by itself: it is kept with a user the app's
            authentication knows, and without one nothing tells whom the
            request is from.
        by_key: Who the cache's own key says the request is from, or
            `None` if the cache has no such key or it named nobody.
    """
    # Which headers tell callers apart is the cache's to be told, once, and not for
    # each route to find out.
    keyed = any(name in request.headers for name in unnamed)
    carried = tuple(tuple(request.headers.getlist(name)) for name in (*credentials, *unnamed))
    by_header = any(carried)
    if by_key is not None:
        allowed = _scopes(request)
        apart = None if allowed is None else ("caller", by_key, allowed)
        seen = signed_in_user(request)
        # The user and what identifies it: an endpoint may put another in its place, or
        # change the one that is there.
        known = None if seen is None else (seen, _identity(seen))
        return Caller(signed=True, apart=apart, by_header=by_header, user=known)
    user = signed_in_user(request)
    if user is None and not by_header:
        return Caller(signed=False, apart=(carried, None))
    who = None if user is None else _identity(user)
    allowed = None if user is None else _scopes(request)
    if (who is None or allowed is None) and (keyed or not (named and by_header)):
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
